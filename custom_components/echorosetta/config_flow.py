"""配置流程：界面里选实体、选音箱、确认哪些是米家设备。"""

import logging

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigFlow, OptionsFlow
from homeassistant.core import callback
from homeassistant.helpers import selector

from .const import (
    CONF_ALLOW_MI, CONF_CONFIRM, CONF_ENABLED, CONF_ENTITIES, CONF_MI_ENTITIES,
    CONF_SPEAKER, CONF_SPEAKERS, CONF_VERIFY, CONF_WEBHOOK_ID, CONF_WEBHOOK_URL,
    DEFAULT_NAME, DEFAULT_VERIFY, DOMAIN, SUPPORTED_DOMAINS, entity_list,
)
from .control import MI_HARD_PLATFORMS, MI_PLATFORMS

_LOGGER = logging.getLogger(__name__)


def _ha_base_url(hass):
    """HA 自己认为的可访问地址；拿不到返回空串。

    不要用 hass.config.api.base_url —— 2026.x 已经没这个属性了。
    """
    try:
        from homeassistant.helpers.network import get_url

        # allow_internal=True：优先「内部地址」，局域网里采集器才连得上
        return str(get_url(hass, allow_internal=True, allow_cloud=False)).rstrip("/")
    except Exception:
        pass
    for attr in ("internal_url", "external_url"):
        val = getattr(getattr(hass, "config", None), attr, None)
        if val:
            return str(val).rstrip("/")
    return ""


def _webhook_fields(hass, entry):
    """把 webhook 地址放进设置界面，只读展示。

    read_only 是 selector 的通用选项，前端会渲染成不可编辑。
    （HA 表单没有剪贴板按钮，只能选中复制；提交时这个值也会被丢掉）
    """
    data = {**(entry.data or {}), **(entry.options or {})}
    wid = data.get(CONF_WEBHOOK_ID) or ""
    if not wid:
        return {}          # 集成还没 setup 过，id 还没生成
    base = _ha_base_url(hass)
    url = (base + "/api/webhook/" + wid) if base else "/api/webhook/" + wid
    return {
        vol.Optional(CONF_WEBHOOK_URL, default=url): selector.TextSelector(
            selector.TextSelectorConfig(read_only=True)),
    }


def _auto_mi(hass, entities):
    """按集成平台自动判断哪些是米家设备（用户仍可在界面里改）。"""
    from homeassistant.helpers import entity_registry as er

    reg = er.async_get(hass)
    out = []
    for eid in entities or []:
        entry = reg.async_get(eid)
        if entry and entry.platform in MI_PLATFORMS:
            out.append(eid)
    return out


def _mi_hard_ids(hass):
    """注册表里所有「确定是米家」的实体 id，用来在选实体时预先排掉。

    只是前台过滤，判断不出来就返回空（等于不排除）——别让这一步把表单搞崩。
    """
    from homeassistant.helpers import entity_registry as er

    try:
        reg = er.async_get(hass)
        rows = list(reg.entities.values())
    except Exception as exc:      # noqa: BLE001 —— 注册表结构变了也不能拦住配置流程
        _LOGGER.debug("读实体注册表失败，本次不预筛米家设备: %s", exc)
        return []
    return [e.entity_id for e in rows
            if e.platform in MI_HARD_PLATFORMS
            and str(e.entity_id).split(".", 1)[0] in SUPPORTED_DOMAINS]


def _entity_picker(hass, multiple=True, allow_mi=False):
    """可接管实体的选择器。

    默认把确定的米家设备排除掉（小爱自己能控，再接管会执行两遍）。
    但总有例外——小爱认不出的型号、被 Switch as X 包过一层的插件——
    所以给一个开关，勾上就不再排除，由用户自己挑。
    """
    conf = {"multiple": multiple, "domain": SUPPORTED_DOMAINS}
    if not allow_mi:
        mi_ids = _mi_hard_ids(hass)
        if mi_ids:
            conf["exclude_entities"] = mi_ids
    return selector.EntitySelector(selector.EntitySelectorConfig(**conf))


def _speaker_picker():
    """小爱音箱本体。只让选 media_player：停嘴和说话是同一台设备上的两件事。"""
    return selector.EntitySelector(selector.EntitySelectorConfig(
        multiple=True, domain="media_player"))


def _base_schema(hass, cur=None, allow_mi=None):
    cur = cur or {}
    if allow_mi is None:
        allow_mi = bool(cur.get(CONF_ALLOW_MI))
    speakers = entity_list(cur, CONF_SPEAKERS, CONF_SPEAKER)
    return vol.Schema({
        vol.Optional(CONF_ENTITIES,
                     default=cur.get(CONF_ENTITIES) or []):
            _entity_picker(hass, allow_mi=allow_mi),
        vol.Optional(CONF_ALLOW_MI, default=allow_mi):
            selector.BooleanSelector(),
        vol.Optional(CONF_SPEAKERS, default=speakers or vol.UNDEFINED):
            _speaker_picker(),
        vol.Optional(CONF_VERIFY,
                     default=cur.get(CONF_VERIFY, DEFAULT_VERIFY)):
            selector.NumberSelector(selector.NumberSelectorConfig(
                min=0, max=30, step=1, unit_of_measurement="秒",
                mode=selector.NumberSelectorMode.BOX)),
        vol.Optional(CONF_CONFIRM, default=cur.get(CONF_CONFIRM) or []):
            _entity_picker(hass, allow_mi=allow_mi),
        vol.Optional(CONF_ENABLED, default=cur.get(CONF_ENABLED, True)):
            selector.BooleanSelector(),
    })


def _heard_text(hass, entry):
    """采集器最近上报过哪些音箱 —— 显示出来，用户才知道该选哪一台。"""
    import time as _time

    try:
        info = (hass.data.get(DOMAIN) or {}).get(entry.entry_id) or {}
        heard = info.get("heard") or {}
    except Exception:      # noqa: BLE001 —— 显示用，读不到不能拦住配置流程
        heard = {}
    if not isinstance(heard, dict) or not heard:
        return "还没收到过（先把 Webhook 地址填进采集器，再对音箱说一句话）"
    now = _time.time()
    rows = []
    for name, ts in sorted(heard.items(), key=lambda kv: -float(kv[1] or 0))[:5]:
        age = now - float(ts or 0)
        if age < 90:
            ago = "刚刚"
        elif age < 3600:
            ago = "%d 分钟前" % (age // 60)
        elif age < 86400:
            ago = "%d 小时前" % (age // 3600)
        else:
            ago = "%d 天前" % (age // 86400)
        rows.append("%s（%s）" % (name, ago))
    return "、".join(rows)



def _classify_schema(hass, entities, default_mi):
    ents = entities or []
    return vol.Schema({
        vol.Optional(CONF_MI_ENTITIES,
                     default=[e for e in (default_mi or []) if e in ents]):
            selector.EntitySelector(selector.EntitySelectorConfig(
                multiple=True, include_entities=ents)),
    })


def _pick_mi(user_input, ents):
    """只留下还在可接管列表里的米家实体，别留下已删掉的野指针。"""
    keep = set(ents or [])
    mi = [e for e in (user_input or {}).get(CONF_MI_ENTITIES) or [] if e in keep]
    return {CONF_MI_ENTITIES: mi}


class EchoRosettaConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self):
        self._data = {}
        # 实体列表当前是不是已经放开了米家设备。开关从关到开时要把表单重画一次，
        # 否则用户勾上开关提交后，列表里还是看不到米家设备（选择器是静态的）。
        self._mi_open = False

    async def async_step_user(self, user_input=None):
        if self._async_current_entries():
            return self.async_abort(reason="already_configured")
        if user_input is not None:
            want_mi = bool(user_input.get(CONF_ALLOW_MI))
            if want_mi != self._mi_open:
                # 开关刚变过：拿同一份选择重画表单，这一刻才按新状态决定排不排米家
                self._mi_open = want_mi
                return self.async_show_form(
                    step_id="user",
                    data_schema=_base_schema(self.hass, user_input, allow_mi=want_mi))
            self._data = dict(user_input)
            return await self.async_step_classify()
        self._mi_open = False
        return self.async_show_form(step_id="user",
                                    data_schema=_base_schema(self.hass))

    async def async_step_classify(self, user_input=None):
        ents = self._data.get(CONF_ENTITIES) or []
        if user_input is not None:
            return self.async_create_entry(
                title=DEFAULT_NAME,
                data={**self._data, **_pick_mi(user_input, ents)})
        if self._data.get(CONF_ALLOW_MI):
            # 用户主动开了「也列出米家设备」，勾进来的就是他确认要接管的，
            # 不再当米家设备排除 —— 排除掉就等于刚放进来又不执行，白忙一场
            return self.async_create_entry(
                title=DEFAULT_NAME, data={**self._data, CONF_MI_ENTITIES: []})
        auto = _auto_mi(self.hass, ents)
        if not auto:
            # 米家设备在选择器里已经排掉了，没有需要复核的 —— 少让用户点一次
            return self.async_create_entry(
                title=DEFAULT_NAME, data={**self._data, CONF_MI_ENTITIES: []})
        return self.async_show_form(
            step_id="classify",
            data_schema=_classify_schema(self.hass, ents, auto),
            description_placeholders={"count": str(len(ents))})

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry):
        return EchoRosettaOptionsFlow()


class EchoRosettaOptionsFlow(OptionsFlow):
    # 别在 __init__ 里给 self.config_entry 赋值：新版本 HA 由框架注入，
    # 自己赋值会抛 AttributeError（表现为 options 流程 500 / UnknownEntry）
    _data = None
    _mi_open = False

    def _current(self):
        return {**self.config_entry.data, **self.config_entry.options}

    async def async_step_init(self, user_input=None):
        cur = self._current()
        ph = {"heard": _heard_text(self.hass, self.config_entry)}
        if user_input is not None:
            # 顶部两个 webhook 字段只是展示，改了也不落库（id 由 HA 生成）
            self._data = {k: v for k, v in user_input.items()
                          if k not in (CONF_WEBHOOK_URL, CONF_WEBHOOK_ID)}
            want_mi = bool(self._data.get(CONF_ALLOW_MI))
            if want_mi != self._mi_open:
                self._mi_open = want_mi
                merged = {**cur, **self._data}
                schema = {**_webhook_fields(self.hass, self.config_entry),
                          **_base_schema(self.hass, merged, allow_mi=want_mi).schema}
                return self.async_show_form(step_id="init",
                                            data_schema=vol.Schema(schema),
                                            description_placeholders=ph)
            return await self.async_step_classify()
        self._data = {}
        self._mi_open = bool(cur.get(CONF_ALLOW_MI))
        schema = {**_webhook_fields(self.hass, self.config_entry),
                  **_base_schema(self.hass, cur, allow_mi=self._mi_open).schema}
        return self.async_show_form(step_id="init", data_schema=vol.Schema(schema),
                                    description_placeholders=ph)

    async def async_step_classify(self, user_input=None):
        cur = self._current()
        ents = (self._data or {}).get(CONF_ENTITIES) or []
        if user_input is not None:
            merged = {**cur, **(self._data or {}), **_pick_mi(user_input, ents)}
            return self.async_create_entry(title="", data=merged)
        if (self._data or {}).get(CONF_ALLOW_MI):
            # 同上：开了这个开关，选中的米家设备就是要接管的
            merged = {**cur, **(self._data or {}), CONF_MI_ENTITIES: []}
            return self.async_create_entry(title="", data=merged)
        # 老配置里的米家清单可能指向已经不在可接管列表里的实体，先按当前选择过滤
        default = [e for e in (cur.get(CONF_MI_ENTITIES) or []) if e in ents]
        if not default:
            default = _auto_mi(self.hass, ents)
        if not default:
            # 选的里面没有米家，复核这屏没内容可给，直接存
            return self.async_create_entry(
                title="", data={**cur, **(self._data or {}), CONF_MI_ENTITIES: []})
        return self.async_show_form(
            step_id="classify",
            data_schema=_classify_schema(self.hass, ents, default),
            description_placeholders={"count": str(len(ents))})
