"""配置流程：界面里选实体、选音箱、确认哪些是米家设备。"""

import logging

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigFlow, OptionsFlow
from homeassistant.core import callback
from homeassistant.helpers import selector

from .const import (
    CONF_CONFIRM, CONF_ENABLED, CONF_ENTITIES, CONF_MI_ENTITIES, CONF_NOTIFIES,
    CONF_NOTIFY, CONF_SPEAKER, CONF_SPEAKERS, CONF_VERIFY, CONF_WEBHOOK_ID,
    CONF_WEBHOOK_URL, DEFAULT_NAME, DEFAULT_VERIFY, DOMAIN, SUPPORTED_DOMAINS,
    entity_list,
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


def _entity_picker(hass, multiple=True):
    """可接管实体的选择器：米家的不出现在列表里。"""
    conf = {"multiple": multiple, "domain": SUPPORTED_DOMAINS}
    mi_ids = _mi_hard_ids(hass)
    if mi_ids:
        conf["exclude_entities"] = mi_ids
    return selector.EntitySelector(selector.EntitySelectorConfig(**conf))


def _base_schema(hass, cur=None):
    cur = cur or {}
    return vol.Schema({
        vol.Optional(CONF_ENTITIES,
                     default=cur.get(CONF_ENTITIES) or []):
            _entity_picker(hass),
        vol.Optional(CONF_SPEAKERS,
                     default=entity_list(cur, CONF_SPEAKERS, CONF_SPEAKER) or vol.UNDEFINED):
            selector.EntitySelector(selector.EntitySelectorConfig(
                multiple=True, domain="media_player")),
        vol.Optional(CONF_NOTIFIES,
                     default=entity_list(cur, CONF_NOTIFIES, CONF_NOTIFY) or vol.UNDEFINED):
            selector.EntitySelector(selector.EntitySelectorConfig(
                multiple=True, domain="notify")),
        vol.Optional(CONF_VERIFY,
                     default=cur.get(CONF_VERIFY, DEFAULT_VERIFY)):
            selector.NumberSelector(selector.NumberSelectorConfig(
                min=0, max=30, step=1, unit_of_measurement="秒",
                mode=selector.NumberSelectorMode.BOX)),
        vol.Optional(CONF_CONFIRM, default=cur.get(CONF_CONFIRM) or []):
            _entity_picker(hass),
        vol.Optional(CONF_ENABLED, default=cur.get(CONF_ENABLED, True)):
            selector.BooleanSelector(),
    })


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

    async def async_step_user(self, user_input=None):
        if self._async_current_entries():
            return self.async_abort(reason="already_configured")
        if user_input is not None:
            self._data = dict(user_input)
            return await self.async_step_classify()
        return self.async_show_form(step_id="user",
                                    data_schema=_base_schema(self.hass))

    async def async_step_classify(self, user_input=None):
        ents = self._data.get(CONF_ENTITIES) or []
        if user_input is not None:
            return self.async_create_entry(
                title=DEFAULT_NAME,
                data={**self._data, **_pick_mi(user_input, ents)})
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

    def _current(self):
        return {**self.config_entry.data, **self.config_entry.options}

    async def async_step_init(self, user_input=None):
        if user_input is not None:
            # 顶部两个 webhook 字段只是展示，改了也不落库（id 由 HA 生成）
            self._data = {k: v for k, v in user_input.items()
                          if k not in (CONF_WEBHOOK_URL, CONF_WEBHOOK_ID)}
            return await self.async_step_classify()
        self._data = {}
        cur = self._current()
        schema = {**_webhook_fields(self.hass, self.config_entry),
                  **_base_schema(self.hass, cur).schema}
        return self.async_show_form(step_id="init", data_schema=vol.Schema(schema))

    async def async_step_classify(self, user_input=None):
        cur = self._current()
        ents = (self._data or {}).get(CONF_ENTITIES) or []
        if user_input is not None:
            merged = {**cur, **(self._data or {}), **_pick_mi(user_input, ents)}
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
