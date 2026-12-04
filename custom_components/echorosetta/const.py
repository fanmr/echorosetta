"""常量。"""

DOMAIN = "echorosetta"

CONF_ENTITIES = "entities"
CONF_MI_ENTITIES = "mi_entities"       # 0.3.x「交给小爱」的标记，只读不写，存盘时清空
CONF_ALLOW_MI = "allow_mi"             # 0.4.0 早期版本用过的开关，已由入口菜单取代，只读不写
CONF_SPEAKERS = "speakers"             # 小爱音箱本体（media_player，可多选）
CONF_NOTIFIES = "notifies"             # 0.3.x 手配的播报实体，已废弃：播报实体按音箱自动配对
CONF_SPEAKER = "speaker"               # 0.3.x 的单选字段，只读不写，升级后自动沿用
CONF_NOTIFY = "notify"                 # 0.3.x 遗留（单个播报实体），只读不写
CONF_VERIFY = "verify_delay"
CONF_ENABLED = "enabled"
CONF_CONFIRM = "confirm_entities"      # 需要二次确认的实体（如洗衣机启停）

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
