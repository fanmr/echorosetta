"""配置流程：选可接管实体、选音箱，米家设备单独一屏挑。"""

import logging

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigFlow, OptionsFlow
from homeassistant.core import callback
from homeassistant.helpers import selector

from .const import (
    CONF_ALLOW_MI, CONF_CONFIRM, CONF_ENABLED, CONF_ENTITIES, CONF_MI_ENTITIES,
    CONF_NOTIFIES, CONF_NOTIFY, CONF_SPEAKER, CONF_SPEAKERS, CONF_VERIFY,
    CONF_WEBHOOK_ID, CONF_WEBHOOK_URL, DEFAULT_NAME, DEFAULT_VERIFY, DOMAIN,
    SUPPORTED_DOMAINS, entity_list,
)
from .control import MI_HARD_PLATFORMS

_LOGGER = logging.getLogger(__name__)

# 「下一步挑米家设备」这屏的临时字段，不落库
CONF_MI_PICK = "mi_pick"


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


# 「可接管设备」里不该出现的东西：音箱本体是用来停嘴/补句的，
# 控制它（音量、播放）小爱自己就会，塞进清单只会误勾
_NOT_CONTROLLABLE = ("media_player",)

# 开关面板上的指示灯：接管它没有意义，从两份清单里都剔掉
_NOISE_NAMES = ("指示灯",)


def _scan(hass):
    """扫一遍实体注册表，分成 (米家, 可接管的非米家)。

    判定按**设备**走，不只看集成平台：米家开关的每个按键常被
    `switch_as_x` 包成 light，这些 light 的 platform 是 switch_as_x，
    只按平台判断就会漏掉——用户看到的就是「所有灯还都在第一屏」。
    同一台设备上只要有一个米家平台的实体，这台设备的所有实体都算米家。

    返回值 `(mi, other)`：`mi` 是米家实体 id 集合（第一屏不列，走单独清单）；
    `other` 是其余可接管实体 id 的排序列表；`other` 为 None 表示注册表读不到，
    调用方应退回「按 domain 列全部」。
    """
    from homeassistant.helpers import entity_registry as er

    try:
        rows = list(er.async_get(hass).entities.values())
    except Exception as exc:      # noqa: BLE001 —— 注册表结构变了也不能拦住配置流程
        _LOGGER.debug("读实体注册表失败，本次不预筛米家设备: %s", exc)
        return set(), None
    mi_devs = {e.device_id for e in rows
               if e.platform in MI_HARD_PLATFORMS and e.device_id}
    mi, other = set(), []
    for e in rows:
        domain = str(e.entity_id).split(".", 1)[0]
        if domain not in SUPPORTED_DOMAINS or domain in _NOT_CONTROLLABLE:
            continue
        if any(n in str(e.original_name or e.name or "") for n in _NOISE_NAMES):
            continue
        if e.platform in MI_HARD_PLATFORMS or e.device_id in mi_devs:
            mi.add(e.entity_id)
        else:
            other.append(e.entity_id)
    _LOGGER.debug("米家设备 %d 台（%d 个实体），其余可接管 %d 个",
                  len(mi_devs), len(mi), len(other))
    return mi, sorted(other)


def _mi_hard_ids(hass):
    """米家实体 id 列表（第一屏不列，下一步单独挑）。"""
    return sorted(_scan(hass)[0])


def _entity_picker(ids, multiple=True):
    """可接管实体的选择器。

    用**白名单**而不是 `exclude_entities`：实测某些前端版本上
    `domain` + `exclude_entities` 一起给时排除不生效，米家实体照样列出来
    （用户报的就是「第一屏还能看到米家的指示灯」）。白名单只会列出这些，
    多一个都进不来。

    ids 为 None（读不到注册表）时退回按 domain 列全部。
    """
    if ids is None:
        conf = {"multiple": multiple, "domain": SUPPORTED_DOMAINS}
    else:
        # 空列表会让 HA 认为「没限制」而列出全部，占位一个不存在的实体挡住
        conf = {"multiple": multiple,
                "include_entities": list(ids) or ["sensor.echorosetta_none"]}
    return selector.EntitySelector(selector.EntitySelectorConfig(**conf))


def _base_schema(hass, cur=None):
    cur = cur or {}
    mi_ids, others = _scan(hass)
    # 0.3.x 遗留：mi_entities 里的是「交给小爱、HA 不执行」的，别当成已接管显示
    retired = set(cur.get(CONF_MI_ENTITIES) or [])
    ents = [e for e in (cur.get(CONF_ENTITIES) or []) if e not in retired]
    confirm = [e for e in (cur.get(CONF_CONFIRM) or []) if e not in retired]
    # 白名单 = 非米家全集 + 已经配过的（可接管 + 二次确认）。
    # 已配的必须列出来：挑完米家设备回到这一屏时，用户得能看见它们、
    # 也能当场取消；不列就等于「配了却看不见」，只能再去米家那一屏翻。
    if others is None:
        allowed = None
    else:
        allowed = sorted(set(others) | set(ents) | set(confirm))
    speakers = entity_list(cur, CONF_SPEAKERS, CONF_SPEAKER)
    notifies = entity_list(cur, CONF_NOTIFIES, CONF_NOTIFY)
    return vol.Schema({
        vol.Optional(CONF_ENTITIES, default=ents):
            _entity_picker(allowed),
        vol.Optional(CONF_ALLOW_MI,
                     default=bool(cur.get(CONF_ALLOW_MI))):
            selector.BooleanSelector(),
        vol.Optional(CONF_SPEAKERS, default=speakers or vol.UNDEFINED):
            selector.EntitySelector(selector.EntitySelectorConfig(
                multiple=True, domain="media_player")),
        vol.Optional(CONF_NOTIFIES, default=notifies or vol.UNDEFINED):
            selector.EntitySelector(selector.EntitySelectorConfig(
                multiple=True, domain="notify")),
        vol.Optional(CONF_VERIFY,
                     default=cur.get(CONF_VERIFY, DEFAULT_VERIFY)):
            selector.NumberSelector(selector.NumberSelectorConfig(
                min=0, max=30, step=1, unit_of_measurement="秒",
                mode=selector.NumberSelectorMode.BOX)),
        vol.Optional(CONF_CONFIRM, default=confirm):
            _entity_picker(allowed),
        vol.Optional(CONF_ENABLED, default=cur.get(CONF_ENABLED, True)):
            selector.BooleanSelector(),
    })


def _mi_pick_schema(mi_ids, default):
    """只列米家设备的清单。

    单独一屏不只是为了少几个选项：米家设备动辄上百台，混在通用列表里
    根本没法挑；更要紧的是换一屏必然重建表单 —— 在同一个 step 里换 schema，
    前端不一定会重新拉列表（实测勾了开关，列表纹丝不动）。
    """
    return vol.Schema({
        vol.Optional(CONF_MI_PICK, default=default):
            selector.EntitySelector(selector.EntitySelectorConfig(
                multiple=True,
                include_entities=sorted(mi_ids) or ["sensor.echorosetta_none"])),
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


class EchoRosettaConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self):
        self._data = {}

    async def async_step_user(self, user_input=None):
        if self._async_current_entries():
            return self.async_abort(reason="already_configured")
        if user_input is not None:
            self._data = dict(user_input)
            return await self.async_step_mi_pick()
        # 从米家清单回来时，_data 里已经是挑完的结果 —— 要显示出来
        return self.async_show_form(step_id="user",
                                    data_schema=_base_schema(self.hass, self._data))

    async def async_step_mi_pick(self, user_input=None):
        mi_ids = set(_mi_hard_ids(self.hass))
        ents = list(self._data.get(CONF_ENTITIES) or [])
        if not self._data.get(CONF_ALLOW_MI) or not mi_ids:
            # 没勾开关，或者集成里压根没有米家设备 —— 直接存。
            # mi_entities 是 0.3.x「交给小爱」的标记，这一版不再产生，存盘时清掉
            self._data[CONF_MI_ENTITIES] = []
            return self.async_create_entry(title=DEFAULT_NAME, data=dict(self._data))
        if user_input is not None:
            picked = [e for e in (user_input.get(CONF_MI_PICK) or []) if e in mi_ids]
            keep = [e for e in ents if e not in mi_ids]
            self._data[CONF_ENTITIES] = list(dict.fromkeys(keep + picked))
            # 挑完就关掉开关、回第一屏：让用户看到最终清单再提交保存。
            # 不关的话，回第一屏再提交会又进这一屏，来回打转。
            self._data[CONF_ALLOW_MI] = False
            return await self.async_step_user()
        return self.async_show_form(
            step_id="mi_pick",
            data_schema=_mi_pick_schema(mi_ids, [e for e in ents if e in mi_ids]),
            description_placeholders={"count": str(len(mi_ids))})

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
            return await self.async_step_mi_pick()
        # 从米家清单回来时保留 _data，让它覆盖 entry 里的旧值
        cur = {**self._current(), **(self._data or {})}
        schema = {**_webhook_fields(self.hass, self.config_entry),
                  **_base_schema(self.hass, cur).schema}
        return self.async_show_form(
            step_id="init", data_schema=vol.Schema(schema),
            description_placeholders={"heard": _heard_text(self.hass, self.config_entry)})

    async def async_step_mi_pick(self, user_input=None):
        merged = {**self._current(), **(self._data or {})}
        mi_ids = set(_mi_hard_ids(self.hass))
        ents = list(merged.get(CONF_ENTITIES) or [])
        if not merged.get(CONF_ALLOW_MI) or not mi_ids:
            merged[CONF_MI_ENTITIES] = []
            self._data = merged
            return self.async_create_entry(title="", data=merged)
        if user_input is not None:
            picked = [e for e in (user_input.get(CONF_MI_PICK) or []) if e in mi_ids]
            keep = [e for e in ents if e not in mi_ids]
            merged[CONF_ENTITIES] = list(dict.fromkeys(keep + picked))
            merged[CONF_ALLOW_MI] = False
            self._data = merged
            return await self.async_step_init()
        return self.async_show_form(
            step_id="mi_pick",
            data_schema=_mi_pick_schema(mi_ids, [e for e in ents if e in mi_ids]),
            description_placeholders={"count": str(len(mi_ids))})
