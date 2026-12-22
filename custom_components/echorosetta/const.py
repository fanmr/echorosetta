"""常量。"""

import re

DOMAIN = "echorosetta"

CONF_ENTITIES = "entities"
CONF_MI_ENTITIES = "mi_entities"       # 0.3.x「交给小爱」的标记，只读不写，存盘时清空
CONF_ALLOW_MI = "allow_mi"             # 0.4.0 早期版本用过的开关，已由入口菜单取代，只读不写
CONF_SPEAKERS = "speakers"             # 小爱音箱本体（media_player，可多选）
CONF_ALIASES = "aliases"               # 别名：{实体ID: [平时怎么叫它]}，名字对不上时的兜底
CONF_NOTIFIES = "notifies"             # 0.3.x 手配的播报实体，已废弃：播报实体按音箱自动配对
CONF_SPEAKER = "speaker"               # 0.3.x 的单选字段，只读不写，升级后自动沿用
CONF_NOTIFY = "notify"                 # 0.3.x 遗留（单个播报实体），只读不写
CONF_VERIFY = "verify_delay"
CONF_ENABLED = "enabled"
CONF_CONFIRM = "confirm_entities"      # 需要二次确认的实体（如洗衣机启停）
CONF_TRACE = "trace_url"               # 采集器地址：执行完把「动了谁、成没成」回传过去

# CONF_WEBHOOK_URL 只是设置界面里的只读展示字段，不参与配置；
# CONF_WEBHOOK_ID 是 HA 生成后存在集成条目里的真 id（用来拼地址）
CONF_WEBHOOK_URL = "webhook_url"
CONF_WEBHOOK_ID = "webhook_id"

DEFAULT_VERIFY = 4
DEFAULT_NAME = "EchoRosetta"

# 实体选择器里允许出现的域（够用即可，避免列表太长）
SUPPORTED_DOMAINS = [
    "light", "switch", "climate", "fan", "vacuum", "cover",
    "media_player", "water_heater", "humidifier", "lock", "input_boolean",
]


def entity_list(opts, key, legacy):
    """取多选实体列表，兼容 0.3.x 的单值（字符串）。

    只有「新字段完全不存在」时才回落到老字段：用户要是把多选清空了
    （存成 `[]`），不该又被 0.3.x 留下的那个值顶回来。
    """
    opts = opts or {}
    val = opts.get(key)
    if val is None:
        val = opts.get(legacy)
    if not val:
        return []
    if isinstance(val, str):
        return [val]
    return [str(v) for v in val if v]


_ALIAS_SEP = ("=", "＝", ":", "：")
_ALIAS_SPLIT = re.compile(r"[,，、;；/\s]+")


def parse_aliases(text):
    """把多行「实体ID = 别名1, 别名2」解析成 `{实体ID: [别名, ...]}`。

    为什么让用户手写而不是自动生成：别名是「我家平时怎么叫它」，
    只有主人知道 —— 也是小爱把「复式」听成「富士」时唯一能兜住的东西。
    解析尽量宽松：不写实体 ID 的行直接忽略，写错了不影响别的行。
    """
    out = {}
    for raw in str(text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        for sep in _ALIAS_SEP:
            if sep in line:
                eid, _, rest = line.partition(sep)
                break
        else:
            continue
        eid = eid.strip()
        if "." not in eid:      # 必须写成 light.xxx / switch.xxx
            continue
        names = [n for n in _ALIAS_SPLIT.split(rest) if n]
        if names:
            out[eid] = names
    return out


def aliases_text(aliases):
    """反向：`{实体ID: [别名]}` → 多行文本（给设置界面回显）。"""
    if not isinstance(aliases, dict):
        return ""
    lines = []
    for eid, names in aliases.items():
        if isinstance(names, str):
            names = [names]
        names = [str(n).strip() for n in (names or []) if str(n).strip()]
        if eid and names:
            lines.append("%s = %s" % (eid, ", ".join(names)))
    return "\n".join(sorted(lines))
