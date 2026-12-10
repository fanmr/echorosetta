"""通用控制：文本 → 找实体 → 生成服务调用。

设计原则（用户要求「尽量用通用的控制方式」）：
  · 不写死具体设备，只按 **domain** 派生服务调用（light/switch/climate/vacuum/...）
  · 设备靠 **区域名 + friendly_name 最长匹配** 识别，加实体就能用，不用改代码
  · 归属（米家 / 非米家）由界面决定，这里只读结果
"""

import logging
import re

try:
    from .pinyin import PINYIN
except ImportError:      # 单文件跑测试、或表没生成时退回纯字形比较
    PINYIN = {}

_LOGGER = logging.getLogger(__name__)

# 这些平台的实体认为是"米家的"，小爱自己能控，HA 不动
# 分两档：确定是米家的，在配置界面里直接从「可接管实体」列表里排掉，用户不用自己筛；
# switch_as_x 只是 Switch as X 包装器，包着米家插座的居多、也可能包别的东西，留着让用户复核
MI_HARD_PLATFORMS = ("xiaomi_home", "xiaomi_miio", "miio", "xiaomi_miot")
MI_PLATFORMS = MI_HARD_PLATFORMS + ("switch_as_x",)

VERB_ON = "on"
# 「打开」和「启动」不是一回事：洗衣机「打开」= 通电，「启动」才开始洗。
# 以前两者都算 VERB_ON，用户说「打开洗衣机」也会被当成启动，确认完就按下启停键。
VERB_START = "start"
VERB_OFF = "off"
VERB_TEMP = "temp"
VERB_UP = "up"
VERB_DOWN = "down"
VERB_PAUSE = "pause"
VERB_PLAY = "play"
VERB_DOCK = "dock"
VERB_MODE = "mode"

# 灯专用
VERB_BRIGHT = "bright"          # 指定百分比：value = 1..100
VERB_BRIGHT_UP = "bright_up"    # 亮一点
VERB_BRIGHT_DOWN = "bright_down"
VERB_BRIGHT_MAX = "bright_max"
VERB_BRIGHT_MIN = "bright_min"
VERB_COLOR_TEMP = "color_temp"  # value = 开尔文
VERB_COLOR = "color"            # value = 英文颜色名

MODE_WORDS = {
    "制冷": "cool", "制热": "heat", "除湿": "dry", "送风": "fan_only",
    "自动": "auto", "暖气": "heat",
}

COLOR_WORDS = {
    "红色": "red", "红的": "red", "蓝色": "blue", "绿的": "green", "绿色": "green",
    "黄色": "yellow", "黄的": "yellow", "紫色": "purple", "橙": "orange",
    "粉色": "pink", "粉红": "pink", "青色": "cyan", "白": "white",
}

# 语音里常见的前后缀，匹配设备名前先剥掉，避免干扰
NOISE = ("请帮我", "帮我", "麻烦", "小爱同学", "小爱", "一下", "把", "请", "给我")

KELVIN_WARM = 2700
KELVIN_NEUTRAL = 4000
KELVIN_COOL = 6500


def normalize(text):
    t = (text or "").strip()
    for w in NOISE:
        t = t.replace(w, "")
    return t.replace(" ", "")


_CN_DIGITS = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3,
              "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_CN_UNITS = {"十": 10, "百": 100, "千": 1000}
_CN_CHARS = "".join(_CN_DIGITS) + "".join(_CN_UNITS)


def cn_to_int(s):
    """把「二十一」转成 21。解析不了返回 None。"""
    if not s:
        return None
    if s.isdigit():
        return int(s)
    total = num = 0
    for ch in s:
        if ch in _CN_DIGITS:
            num = _CN_DIGITS[ch]
        elif ch in _CN_UNITS:
            total += (num or 1) * _CN_UNITS[ch]   # 「十五」前面的空位当 1
            num = 0
        else:
            return None
    return total + num


def find_number(text):
    """从文本里取一个数：先阿拉伯数字，再中文数字。

    小爱把「21」识别成「二十一」是常态（实测 11-28），两套都必须认，
    否则会「一个数字都找不到」→ 认不出动作 → 静默不执行。
    """
    if not text:
        return None
    m = re.search(r"\d{1,4}", text)
    if m:
        return int(m.group(0))
    m = re.search("[" + _CN_CHARS + "]{1,5}", text)
    if m:
        return cn_to_int(m.group(0))
    return None


def _percent(text):
    m = re.search(r"(\d{1,3})\s*(?:%|％|百分之|百分)", text)
    if m:
        return max(1, min(100, int(m.group(1))))
    m = re.search(r"百分之(\d{1,3})", text)
    if m:
        return max(1, min(100, int(m.group(1))))
    m = re.search("百分之([" + _CN_CHARS + "]{1,5})", text)
    if m:
        v = cn_to_int(m.group(1))
        if v:
            return max(1, min(100, v))
    return None


def _light_verb(t):
    """灯：亮度 / 色温 / 颜色 / 开关。注意顺序——「亮度」里含「亮」，先判。"""
    if "最亮" in t or "全亮" in t:
        return VERB_BRIGHT_MAX, None
    if "最暗" in t or "最弱" in t:
        return VERB_BRIGHT_MIN, None
    pct = _percent(t)
    if pct is None:
        # 「亮度调到 30」这种没写百分号的，也按百分比理解；
        # 但「调到 30 度」是温度不是亮度 —— 用「数字+度」这个单位写法区分，
        # 不能用「度」字判断，因为「亮度」本身含「度」
        bright_word = "亮度" in t or "调光" in t or "调到" in t or "调成" in t
        # 「N 度」是温度不是亮度；N 可能是阿拉伯数字也可能是中文数字
        temp_like = bool(re.search(r"(\d{1,3}|[" + _CN_CHARS + r"]{1,5})\s*度", t))
        n = find_number(t)
        if n is not None and bright_word and not temp_like:
            pct = max(1, min(100, n))
    if pct is not None:
        return VERB_BRIGHT, pct
    if "亮度" in t or "调光" in t:
        # 「亮度调到一半」这类没写数字的，按 50%
        return VERB_BRIGHT, 50
    for word, kelvin in (("暖光", KELVIN_WARM), ("黄光", KELVIN_WARM),
                         ("中性光", KELVIN_NEUTRAL),
                         ("白光", KELVIN_COOL), ("冷光", KELVIN_COOL)):
        if word in t:
            return VERB_COLOR_TEMP, kelvin
    for word, name in COLOR_WORDS.items():
        if word in t:
            return VERB_COLOR, name
    if "暖" in t:
        return VERB_COLOR_TEMP, KELVIN_WARM
    if "冷" in t or "白一点" in t:
        return VERB_COLOR_TEMP, KELVIN_COOL
    if "亮" in t or "强" in t:
        return VERB_BRIGHT_UP, None
    if "暗" in t or "弱" in t:
        return VERB_BRIGHT_DOWN, None
    if any(w in t for w in ("关闭", "关掉", "关上")) or "关" in t:
        return VERB_OFF, None
    if any(w in t for w in ("打开", "开启")) or "开" in t:
        return VERB_ON, None
    return None, None


def _climate_verb(t):
    for word, mode in MODE_WORDS.items():
        if word in t:
            return VERB_MODE, mode
    if "度" in t:
        n = find_number(t)
        if n is not None:
            return VERB_TEMP, n
    # 「空调调到 25」这种不带「度」的：只在 16~30 之间认，避免把别的数字当温度
    if "调到" in t or "调成" in t or "设成" in t or "设为" in t:
        n = find_number(t)
        if n is not None and 16 <= n <= 30:
            return VERB_TEMP, n
    if any(w in t for w in ("热一点", "高一点", "调高", "太冷", "暖一点")):
        return VERB_UP, None
    if any(w in t for w in ("冷一点", "低一点", "调低", "太热", "凉一点")):
        return VERB_DOWN, None
    if any(w in t for w in ("关闭", "关掉", "关上", "停止", "停掉")) or "关" in t:
        return VERB_OFF, None
    if any(w in t for w in ("启动", "开始")):
        return VERB_START, None
    if any(w in t for w in ("打开", "开启", "开一下")) or "开" in t:
        return VERB_ON, None
    return None, None


def _generic_verb(t):
    if "暂停" in t:
        return VERB_PAUSE, None
    if any(w in t for w in ("继续播放", "接着放", "开始播放")):
        return VERB_PLAY, None
    if any(w in t for w in ("回充", "回冲", "回去", "回家", "充电", "回座")):
        return VERB_DOCK, None
    if any(w in t for w in ("关闭", "关掉", "关上", "停止", "停掉")) or "关" in t:
        return VERB_OFF, None
    if any(w in t for w in ("启动", "开始")):
        return VERB_START, None
    if any(w in t for w in ("打开", "开启", "开一下")) or "开" in t:
        return VERB_ON, None
    return None, None


def extract_verb(text, domain=None):
    """按设备域解析动作。domain 为空时用通用规则（老行为）。"""
    t = normalize(text)
    if domain == "light":
        return _light_verb(t)
    if domain == "climate":
        return _climate_verb(t)
    return _generic_verb(t)


# ---------------- 名字匹配 ----------------
#
# 小爱的 ASR 很少一字不差：实测把「复式」听成「富士」（fushi）、「洗干」听成
# 「树干」，设备名「复式洗衣机电源」就再也匹配不上，用户说半天没反应。
# 所以匹配分四档，从硬到软：
#   ① 完全一样            v == q
#   ② 整串名字出现在口令里  v in q      「打开北卧空调」
#   ③ 口令里的名字出现在实体名里 q in v  「打开洗衣机」→「复式滚筒洗衣机」
#   ④ 字形/拼音相似        同音字也算一样  「富士洗衣机」→「复式洗衣机电源」
# ④ 只在「明显领先第二名」时才用 —— 宁可反问一句，也别开错设备。

_NAME_PUNCT = re.compile(r"[\s\-_·:：()（）\[\]【】/，,。.、！!？?~～\"'“”‘’的]+")

# 口令里的动作词：比较「叫的是哪台设备」时先剥掉，「打开」不参与相似度
_ACTION_NOISE = ("请帮我", "帮我", "麻烦", "小爱同学", "小爱", "给我", "一下", "把", "请",
                 "打开", "开启", "启动", "开始", "关掉", "关闭", "关上", "停止", "暂停", "继续",
                 "调到", "调成", "设置", "设为", "设成")

# 念名字时不必带上的尾巴：「复式洗衣机电源」念作「复式洗衣机」
# 「启停」同理：问「确定要启动复式洗衣机启停吗」太别扭
_SPEAK_TAIL = ("电源", "开关", "插座", "插头", "启停")

SOFT_MIN = 0.6        # 字形/拼音相似度低于这个不认
SOFT_MARGIN = 0.05    # 用「相似」结果时，必须比第二名高出这么多
DISTINCT_MIN = 0.45   # 并列后比「区别词」：低于这个就当没对上，宁可反问
DISTINCT_MARGIN = 0.15  # 区别词也得拉开差距，否则还是反问
HARD_SCORE = 0.9      # 完全命中 / 整串包含的分数下限，比它高就算「硬匹配」
ACCEPT_MIN = 0.7      # 连这个都不到就当没提设备


def _flat(text):
    """去标点空白、转小写 —— 只留字，标点差异不该影响匹配。"""
    return _NAME_PUNCT.sub("", str(text or "")).lower()


def _core(text):
    """口令的「设备名部分」：剥掉动作词和语气词。"""
    q = _flat(text)
    for w in _ACTION_NOISE:
        q = q.replace(w, "")
    return q.strip("吧啊呀呢嘛哦啦")


# 能控的域：全屋再找一遍时只看这些，免得「今天天气」撞上 weather 之类的实体
CONTROL_DOMAINS = ("light", "switch", "climate", "fan", "cover", "vacuum",
                   "water_heater", "humidifier", "media_player", "input_boolean")

# 放歌、切歌、音量这类：小爱本来就会，音箱/电视也大多不在接管清单里。
# 单独归一类，别混进「没听出说的是哪台设备」——那句话对用户没有任何信息量。
#
# 只收「播放器才有的说法」。两条边界别踩：
#   ① 不收单独的「停止」「继续」——「停止洗衣」「继续烘干」是家电动作，
#      收了会把该说「未纳入接管」的句子错标成播放类；
#   ② 不收「调大」「调小」——「把灯调大一点」不是放歌。音量只看「音量/声音」。
MEDIA_WORDS = (
    # 播放 / 暂停（「暂停播放」既是暂停也是播放，只写「暂停」就够）
    "播放", "暂停", "停止播放", "继续播放", "接着放", "接着播", "别放了", "不听了",
    "放首", "放一首", "放个", "放点", "放音乐", "来首", "来一首", "来点音乐", "来首歌",
    "放歌", "音乐", "唱歌", "唱首", "唱一首",
    "听歌", "听音乐", "听广播", "听收音机", "听书", "听小说", "听相声", "听新闻",
    "相声", "评书", "戏曲", "播新闻",
    # 换曲 / 选集 / 进度
    "下一首", "上一首", "下一曲", "上一曲", "下一集", "上一集", "下一段", "上一段",
    "切歌", "换一首", "换首歌", "换个台", "换台", "切台",
    "快进", "快退", "倍速", "慢放",
    # 音量
    "音量", "声音", "大声", "小声", "大点声", "小点声", "大声点", "小声点", "静音",
    # 循环方式
    "单曲循环", "列表循环", "随机播放", "顺序播放", "循环播放",
    # 音频源
    "电台", "收音机", "播客",
)


def looks_media(text):
    """像是「放歌 / 暂停 / 调音量」这类娱乐指令。"""
    q = _flat(text)
    return any(w in q for w in MEDIA_WORDS)


def controllable_entities(hass):
    """全屋能控的实体 id（不含 sensor / binary_sensor 这类只读的）。"""
    out = []
    for domain in CONTROL_DOMAINS:
        try:
            out.extend(hass.states.async_entity_ids(domain))
        except Exception:      # noqa: BLE001 —— 老版本/桩没有这个方法也不该炸
            continue
    return out


def has_action(text):
    """这句话里有没有「要干什么」（打开 / 调高 / 回充 / 播放…），不关心哪台设备。"""
    for domain in CONTROL_DOMAINS:
        try:
            if extract_verb(text, domain)[0]:
                return True
        except Exception:      # noqa: BLE001
            continue
    return False


def is_mi_entity(hass, eid):
    """这台设备是不是米家的：同设备只要有一个米家平台实体就算。

    米家开关常被 switch_as_x 包成 light，只看自己的 platform 会漏 ——
    配置界面里已经为这件事踩过一次（见 config_flow._scan）。
    """
    try:
        from homeassistant.helpers import entity_registry as er

        entries = list(er.async_get(hass).entities.values())
    except Exception:      # noqa: BLE001
        return False
    me = next((e for e in entries if getattr(e, "entity_id", "") == eid), None)
    if me is None:
        return False
    if me.platform in MI_HARD_PLATFORMS:
        return True
    did = getattr(me, "device_id", None)
    return bool(did) and any(
        getattr(e, "device_id", None) == did and e.platform in MI_HARD_PLATFORMS
        for e in entries)


def _same_char(a, b):
    """同字，或同音（多音字任一读音相同）。"""
    if a == b:
        return True
    pa, pb = PINYIN.get(a), PINYIN.get(b)
    return bool(pa and pb and set(pa) & set(pb))


def _lcs(a, b):
    """最长公共子序列长度，同音字算相等（顺序仍然要对）。"""
    if not a or not b:
        return 0
    prev = [0] * (len(b) + 1)
    for ca in a:
        cur = [0]
        for j, cb in enumerate(b, 1):
            if _same_char(ca, cb):
                cur.append(prev[j - 1] + 1)
            else:
                cur.append(max(prev[j], cur[j - 1]))
        prev = cur
    return prev[-1]


def _similar(a, b):
    """0~1：同音且同序的比例为主，字都出现过的比例为辅。

    ASR 出错有两种：同音换字（复式→富士，顺序没乱）和多字错字（洗干→树干，
    顺序会乱）。前者靠「同序」抓住，后者只能看「字重合」，所以给同序更高权重。
    """
    if not a or not b:
        return 0.0
    order = _lcs(a, b) / len(a)
    bag = len(set(a) & set(b)) / len(set(a))
    return 0.7 * order + 0.3 * bag


def _looks(hass, eid, aliases=None):
    """一个实体能被怎么叫：[(叫法, 能不能用「相似」算法)]。

    「区域 + 名字」（卫生间洗干一体机电源）只参与整串包含，不参与相似度 ——
    否则「打开卫生间的灯」这类句子会和卫生间里所有长名字糊在一起。
    """
    from homeassistant.helpers import area_registry as ar
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er

    try:
        entry = er.async_get(hass).async_get(eid)
    except Exception:      # noqa: BLE001
        entry = None

    state = hass.states.get(eid)
    name = _flat((state.attributes.get("friendly_name") if state else "")
                 or (entry.original_name if entry else "")
                 or eid.split(".", 1)[-1])

    area = ""
    if entry is not None and getattr(entry, "area_id", None):
        try:
            a = ar.async_get(hass).async_get_area(entry.area_id)
            area = _flat(a.name if a and a.name else "")
        except Exception:      # noqa: BLE001
            area = ""

    # 设备名往往才是用户嘴里的叫法：「复式滚筒洗衣机」vs 实体名「复式洗衣机电源」
    dev = ""
    if entry is not None and getattr(entry, "device_id", None):
        try:
            d = dr.async_get(hass).async_get(entry.device_id)
            dev = _flat(d.name if d and d.name else "")
        except Exception:      # noqa: BLE001
            dev = ""

    out = []

    def add(value, soft=True):
        if value and len(value) >= 2 and (value, soft) not in out:
            out.append((value, soft))

    for base in (name, area + name):
        soft = base == name
        add(base, soft)
        for tail in _SPEAK_TAIL:      # 「…电源」去掉尾巴再存一份
            if base.endswith(tail) and len(base) > len(tail) + 1:
                add(base[: -len(tail)], soft)
    for base in (dev, area + dev):
        add(base, base == dev)
    for alias in (aliases or {}).get(eid) or []:
        add(_flat(alias), True)
    return out


def _name_score(q, core, variant, soft=True):
    """这句话有多大把握是在叫这个名字（0~1）。"""
    if not variant or len(variant) < 2:
        return 0.0
    if variant == q:
        return 1.0
    if variant in q:                 # 名字完整出现在口令里，越长越可信
        return round(0.95 + min(len(variant), 20) / 500.0, 3)
    if len(q) >= 2 and q in variant:  # 口令里只说了简称
        return round(0.90 + min(len(q), 20) / 500.0, 3)
    # 「洗干」→「洗干一体机」：只说了名字的开头/结尾，也是明确的指代
    if len(core) >= 2 and (variant.startswith(core) or variant.endswith(core)):
        return round(0.90 + min(len(core), 20) / 500.0, 3)
    if soft and len(core) >= 3:
        r = _similar(core, variant)
        if r >= SOFT_MIN:
            return round(0.55 + 0.4 * r, 3)
    return 0.0


def device_label(hass, eid):
    """念给用户听的名字：优先设备名，没有再退回实体名。

    有些集成拿序列号当设备名（gree 的 `b0e4aaec`），念出来用户根本听不懂，
    所以只在设备名是中文时才用它。
    """
    try:
        from homeassistant.helpers import device_registry as dr
        from homeassistant.helpers import entity_registry as er

        entry = er.async_get(hass).async_get(eid)
        if entry is not None and getattr(entry, "device_id", None):
            d = dr.async_get(hass).async_get(entry.device_id)
            if d is not None and d.name and any("\u4e00" <= ch <= "\u9fff" for ch in d.name):
                return str(d.name)
    except Exception:      # noqa: BLE001
        pass
    return display_name(hass, eid)


def display_name(hass, eid):
    """念出来的实体名：「复式洗衣机电源」→「复式洗衣机」。"""
    state = hass.states.get(eid)
    name = str((state.attributes.get("friendly_name") if state else "") or eid)
    name = name.replace(" ", "")
    for tail in _SPEAK_TAIL:
        if name.endswith(tail) and len(name) > len(tail) + 1:
            name = name[: -len(tail)]
            break
    return name


def _role_rank(hass, eid, q):
    """同一台设备上并列时选哪个：说「启停」就选启停，默认选电源。

    这里看**原始**实体名：display_name 会把「启停」当尾巴削掉，削完两台一模一样。
    """
    state = hass.states.get(eid)
    name = _flat((state.attributes.get("friendly_name") if state else "") or eid)
    wants_start = any(w in q for w in ("启停", "启动", "开始", "运行"))
    if wants_start:
        return 1 if "启停" in name else 0
    return 0 if "启停" in name else 1


def _by_distinct(hass, text, items, aliases=None):
    """并列之后，剥掉品类词，只比剩下的「区别词」再判一次。

    为什么需要这一步：实测「打开树干洗衣机」，两台得分**精确相等**（0.790）——
    因为「洗衣机」三个字是共有的品类词，谁的名字里有它谁就占满分数，
    真正能区分的那两个字（树干 / 富士 / 复式）反而被淹没了。看分数的算法
    分不出来，人一眼就能分。

    做法：先找出「口令的后缀、且出现在某台名字里」的最长片段当代词
    （「树干洗衣机」→「洗衣机」），剥掉之后拿剩下的（「树干」）去比：
      「树干」vs「洗干」 0.50  ✅
      「树干」vs「复式」 0.00
    分不出来（都对不上 / 还是一样像）就返回 None，让调用方反问 —— 宁可问一句。

    items 是 `[(entity_id, 额外的叫法列表)]`。
    """
    q = _core(text)
    if len(q) < 3:
        return None
    pool = {}
    for eid, extra in items:
        names = [v for v, _ in _looks(hass, eid, aliases)]
        names.extend(_flat(e) for e in extra or [] if e)
        pool[eid] = [n for n in names if n]

    # 品类词 = 口令的最长后缀，且它是某一台名字里的连续片段
    cat = ""
    for names in pool.values():
        for v in names:
            for i in range(1, len(q) - 1):
                s = q[i:]
                if len(s) >= 2 and s in v and len(s) > len(cat):
                    cat = s
    if not cat:
        return None
    rest = q.replace(cat, "")
    if len(rest) < 2:
        return None

    scored = []
    for eid, names in pool.items():
        lean = [n.replace(cat, "") for n in names]
        r = max((_similar(rest, n) for n in lean if len(n) >= 2), default=0.0)
        scored.append((r, eid))
    scored.sort(key=lambda x: (-x[0], len(x[1])))
    best = scored[0][0]
    if best < DISTINCT_MIN:
        return None
    if len(scored) > 1 and best - scored[1][0] < DISTINCT_MARGIN:
        return None
    return scored[0][1]


def match_entity_ex(hass, text, candidates, aliases=None):
    """在候选实体里找被提到的那个。

    返回 `(entity_id, 并列的候选)`：
      · 找到 → `(eid, [])`
      · 有几个一样像 → `(None, [(eid, 名字), ...])`，调用方可以反问一句
      · 没提到任何设备 → `(None, [])`
    """
    q = _flat(text)
    core = _core(text)
    if not q:
        return None, []

    rows = []
    for eid in candidates or []:
        score = max((_name_score(q, core, v, soft) for v, soft in _looks(hass, eid, aliases)),
                    default=0.0)
        if score > 0:
            rows.append((score, eid))
    if not rows:
        return None, []
    rows.sort(key=lambda r: (-r[0], len(r[1])))

    top = rows[0][0]
    if top < ACCEPT_MIN:
        return None, []
    margin = 0.001 if top >= HARD_SCORE else SOFT_MARGIN
    near = [(s, e) for s, e in rows if s >= top - margin]

    if len(near) == 1:
        return near[0][1], []

    # 同一台设备上的两个实体（电源 / 启停）不算歧义，按说的词挑一个
    dev_ids = set()
    try:
        from homeassistant.helpers import entity_registry as er

        reg = er.async_get(hass)
        for _, e in near:
            entry = reg.async_get(e)
            dev_ids.add(getattr(entry, "device_id", None))
    except Exception:      # noqa: BLE001
        dev_ids = set()
    if len(dev_ids) == 1 and None not in dev_ids:
        near.sort(key=lambda r: _role_rank(hass, r[1], q), reverse=True)
        return near[0][1], []

    # 还是并列：别再纠缠「两台都像洗衣机」，剥掉品类词只看区别词
    pick = _by_distinct(hass, text, [(e, []) for _, e in near], aliases)
    if pick:
        return pick, []

    return None, [(e, device_label(hass, e)) for _, e in near]


def match_entity(hass, text, candidates, aliases=None):
    """老接口：只要结果，不要歧义信息。"""
    return match_entity_ex(hass, text, candidates, aliases)[0]


# ---------------- 反问答「要 A，还是 B」 ----------------
#
# 实测（12-06）：问「要复式滚筒洗衣机，还是洗干一体机」，用户答「洗干」。
# 答复只有两个字、没有动作词，也不是完整设备名 —— 拿去整表匹配既认不出，
# 还会因为「没有动作」被丢掉。这里只在那两三个候选里选，门槛可以放低：
# 用户刚被点名回答，说「速干」也应当认成「洗干一体机」（ASR 把洗听成速）。

CHOICE_MIN = 0.7      # 答复的分数低于这个就不认，再问一遍
CHOICE_MARGIN = 0.12  # 认的那个必须比第二名高出这么多，否则算没听清

_CHOICE_ORDINALS = (
    (0, ("第一个", "第1个", "第一", "1号", "一号", "前者",
         "前一个", "前面那个", "前面的", "前边那个", "前头那个")),
    (1, ("第二个", "第2个", "第二", "2号", "二号", "后者",
         "后一个", "后面那个", "后面的", "后边那个", "后头那个")),
    (2, ("第三个", "第3个", "第三", "3号", "三号")),
)


def match_choice(hass, text, options, aliases=None):
    """在「要 A，还是 B？」的答复里挑出用户选的那一个。

    options 是 `[(entity_id, 念给用户听的名字)]`，顺序就是问话的顺序。
    返回挑中的 entity_id；两边都沾、或哪个都不像 → None，由调用方再问一遍。
    """
    q = _flat(text)
    core = _core(text)
    if not q or not options:
        return None
    for idx, words in _CHOICE_ORDINALS:      # 「第一个」「后者」这类回答最省事
        if idx < len(options) and any(w in q for w in words):
            return options[idx][0]

    rows = []
    for eid, label in options:
        names = [v for v, _soft in _looks(hass, eid, aliases)]
        if label:
            names.append(_flat(label))
        score = max((_name_score(q, core, v) for v in names), default=0.0)
        if score == 0 and len(core) >= 2:
            # 两字简称放宽一档：「速干」对「洗干一体机」，同序只中一个「干」
            r = max((_similar(core, v) for v in names), default=0.0)
            score = round(0.5 + 0.5 * r, 3) if r >= 0.4 else 0.0
        rows.append((score, eid))
    rows.sort(key=lambda r: (-r[0], len(r[1])))
    if rows[0][0] < CHOICE_MIN:
        return None
    if len(rows) > 1 and rows[0][0] - rows[1][0] < CHOICE_MARGIN:
        # 两边都沾（「树干洗衣机」对两台都是 0.79）：别再问一遍，
        # 剥掉品类词再比一次 ——「树干」对「洗干」就分得开了
        return _by_distinct(
            hass, text, [(eid, [label]) for eid, label in options], aliases)
    return rows[0][1]


# ---------------- 音箱名字 ----------------
#
# 采集器报的是米家设备名（「北卧音箱」），HA 里是 media_player 的实体名 +
# 它挂的那台设备名。两边对不上就不能拿另一台的嘴去说话 —— 实测的
# 「对北卧说话、客厅回好的」就是这么来的。

# 实体名里常带的尾巴：「客厅音箱 播报」「… Play Text」
_SPEAKER_NOISE = ("playtext", "texttospeech", "tts", "语音播报", "播报", "语音")


def norm_name(value):
    """去空格标点、削掉「播报/TTS」这类尾巴，用来比「是不是同一台音箱」。"""
    s = re.sub(r"[\s\-_·:：()（）\[\]【】/]+", "", str(value or "")).lower()
    for noise in _SPEAKER_NOISE:
        if s.endswith(noise) and len(s) > len(noise):
            s = s[: -len(noise)]
    return s


def speaker_keys(hass, eid):
    """这台 media_player 能被怎么称呼：实体名 + 它挂的那台设备的名字。"""
    names = set()
    state = hass.states.get(eid)
    raw = (state.attributes.get("friendly_name") if state else "") or ""
    if raw:
        names.add(norm_name(raw))
    try:
        from homeassistant.helpers import device_registry as dr
        from homeassistant.helpers import entity_registry as er

        entry = er.async_get(hass).async_get(eid)
        if entry is not None and getattr(entry, "device_id", None):
            dev = dr.async_get(hass).async_get(entry.device_id)
            if dev is not None and dev.name:
                names.add(norm_name(dev.name))
    except Exception:      # noqa: BLE001 —— 注册表读不到不影响执行
        pass
    names.discard("")
    return names


def speaker_hit(hass, eid, want):
    """采集器说的这台，和这个 media_player 是不是同一台音箱。"""
    if not want:
        return False
    for key in speaker_keys(hass, eid):
        if key and (key == want or key in want or want in key):
            return True
    return False


def find_speaker(hass, device_name):
    """在 HA 里按名字找这台音箱的 media_player。

    不要求用户在设置里把每台音箱都勾一遍：采集器报「北卧音箱」，HA 里就有
    一台叫「北卧音箱」的设备、下面挂着 media_player，那本来就是它。
    只在**唯一**命中时返回 —— 两台都叫「小爱音箱」时宁可不应声，也不猜错房间。
    """
    want = norm_name(device_name)
    if not want:
        return None
    try:
        from homeassistant.helpers import entity_registry as er

        reg = er.async_get(hass)
        ids = [eid for eid in (getattr(reg, "entities", None) or {})
               if str(eid).startswith("media_player.")]
    except Exception as exc:      # noqa: BLE001 —— 查不到就当没有这台
        _LOGGER.debug("遍历 media_player 失败: %s", exc)
        return None

    hits = []
    for eid in ids:
        try:
            entry = reg.async_get(eid)
        except Exception:      # noqa: BLE001
            entry = None
        if entry is not None and getattr(entry, "disabled_by", None):
            continue          # 禁用的实体不该被当成能出声的那台
        if speaker_hit(hass, eid, want):
            hits.append(eid)
    if len(hits) > 1:
        _LOGGER.debug("「%s」对上多台 media_player（%s），不猜", device_name, hits)
    return hits[0] if len(hits) == 1 else None


def plan(domain, verb, value, state):
    """按 domain 生成 (service, data)。返回 None 表示这个域不支持该动作。"""
    attrs = state.attributes if state else {}
    if domain in ("light", "switch", "fan", "input_boolean", "humidifier"):
        if verb in (VERB_ON, VERB_START):
            return "%s.turn_on" % domain, {}
        if verb == VERB_OFF:
            return "%s.turn_off" % domain, {}
        if domain == "light":
            # 现代 HA 用 supported_color_modes 表达能力（supported_features 里的
            # 亮度/颜色位已废弃），先按能力过滤，避免下发设备不支持的东西
            modes = set(attrs.get("supported_color_modes") or [])
            has_bright = bool(modes - {"onoff"}) or attrs.get("brightness") is not None
            has_ct = "color_temp" in modes
            has_color = bool(modes & {"hs", "rgb", "rgbw", "rgbww", "xy"})
            bright_verbs = (VERB_BRIGHT, VERB_BRIGHT_UP, VERB_BRIGHT_DOWN,
                            VERB_BRIGHT_MAX, VERB_BRIGHT_MIN)
            if verb in bright_verbs and not has_bright:
                return None
            if verb == VERB_COLOR_TEMP and not has_ct:
                return None
            if verb == VERB_COLOR and not has_color:
                return None
            if verb == VERB_BRIGHT and value:
                return "light.turn_on", {"brightness_pct": int(value)}
            if verb == VERB_BRIGHT_UP:
                return "light.turn_on", {"brightness_step_pct": 20}
            if verb == VERB_BRIGHT_DOWN:
                return "light.turn_on", {"brightness_step_pct": -20}
            if verb == VERB_BRIGHT_MAX:
                return "light.turn_on", {"brightness_pct": 100}
            if verb == VERB_BRIGHT_MIN:
                return "light.turn_on", {"brightness_pct": 5}
            if verb == VERB_COLOR_TEMP and value:
                lo = attrs.get("min_color_temp_kelvin") or 2000
                hi = attrs.get("max_color_temp_kelvin") or 6500
                return "light.turn_on", {"color_temp_kelvin": max(lo, min(hi, int(value)))}
            if verb == VERB_COLOR and value:
                return "light.turn_on", {"color_name": value}
    if domain == "climate":
        if verb in (VERB_ON, VERB_START):
            return "climate.turn_on", {}
        if verb == VERB_OFF:
            return "climate.turn_off", {}
        if verb == VERB_TEMP:
            lo = attrs.get("min_temp", 16)
            hi = attrs.get("max_temp", 30)
            return "climate.set_temperature", {"temperature": max(lo, min(hi, value))}
        if verb in (VERB_UP, VERB_DOWN):
            cur = attrs.get("temperature")
            if cur is None:
                return None
            lo = attrs.get("min_temp", 16)
            hi = attrs.get("max_temp", 30)
            nxt = cur + (2 if verb == VERB_UP else -2)
            return "climate.set_temperature", {"temperature": max(lo, min(hi, nxt))}
        if verb == VERB_MODE and value:
            return "climate.set_hvac_mode", {"hvac_mode": value}
    if domain == "vacuum":
        if verb in (VERB_ON, VERB_START):
            return "vacuum.start", {}
        if verb in (VERB_OFF, VERB_DOCK):
            return "vacuum.return_to_base", {}
        if verb == VERB_PAUSE:
            return "vacuum.pause", {}
    if domain == "cover":
        if verb in (VERB_ON, VERB_START):
            return "cover.open_cover", {}
        if verb == VERB_OFF:
            return "cover.close_cover", {}
        if verb == VERB_PAUSE:
            return "cover.stop_cover", {}
    if domain == "media_player":
        if verb in (VERB_ON, VERB_PLAY, VERB_START):
            return "media_player.media_play", {}
        if verb in (VERB_OFF, VERB_PAUSE):
            return "media_player.media_pause", {}
    if domain == "water_heater":
        if verb in (VERB_ON, VERB_START):
            return "water_heater.turn_on", {}
        if verb == VERB_OFF:
            return "water_heater.turn_off", {}
        if verb == VERB_TEMP:
            return "water_heater.set_temperature", {"temperature": value}
    if domain == "lock":
        if verb == VERB_OFF:
            return "lock.lock", {}
        if verb == VERB_ON:
            return "lock.unlock", {}
    return None


def expect(domain, service, extra, state):
    """回查时「应该变成什么」—— 按实际下发的那条服务推，返回一组检查项。

    返回 None 表示这台设备判不了，别拿它判失败：
      · button / scene / script 这类根本没有持续状态；
      · L05C 那种 media_player 的状态永远停在 `on`（pause 空转），
        按状态判会把每次正常播放都记成「没响应」。
    检查项是 dict：attr（None 表示看 state 本身）、op（eq/ne/in/near/changed）、value/tol。
    """
    extra = extra or {}

    def _state(op, value):
        return {"attr": None, "op": op, "value": value}

    checks = []
    if domain in ("light", "switch", "fan", "input_boolean", "humidifier"):
        if service.endswith(".turn_on"):
            checks.append(_state("eq", "on"))
            # 带参数的 turn_on 顺手把参数也验了：只验「变 on」会把
            # 「灯亮了但亮度没调过去」当成成功
            if "brightness_pct" in extra:
                checks.append({"attr": "brightness", "op": "near",
                               "value": round(float(extra["brightness_pct"]) * 2.55),
                               "tol": 14})
            if "brightness_step_pct" in extra:
                checks.append({"attr": "brightness", "op": "changed",
                               "was": (state.attributes if state else {}).get("brightness")})
            if "color_temp_kelvin" in extra:
                checks.append({"attr": "color_temp_kelvin", "op": "near",
                               "value": int(extra["color_temp_kelvin"]), "tol": 400})
            if "color_name" in extra:
                checks.append({"attr": "rgb_color", "op": "changed",
                               "was": (state.attributes if state else {}).get("rgb_color")})
        elif service.endswith(".turn_off"):
            checks.append(_state("eq", "off"))
        else:
            return None
    elif domain == "climate":
        if service.endswith(".turn_on"):
            # 开空调是回到上次的模式（cool/heat…），不一定是 on
            checks.append(_state("ne", "off"))
        elif service.endswith(".turn_off"):
            checks.append(_state("eq", "off"))
        elif "temperature" in extra:
            checks.append({"attr": "temperature", "op": "near",
                           "value": float(extra["temperature"]), "tol": 0.6})
        elif "hvac_mode" in extra:
            checks.append(_state("eq", extra["hvac_mode"]))   # climate 的 state 就是模式
        else:
            return None
    elif domain == "water_heater":
        if service.endswith(".turn_on"):
            checks.append(_state("ne", "off"))
        elif service.endswith(".turn_off"):
            checks.append(_state("eq", "off"))
        elif "temperature" in extra:
            checks.append({"attr": "temperature", "op": "near",
                           "value": float(extra["temperature"]), "tol": 0.6})
        else:
            return None
    elif domain == "lock":
        checks.append(_state("eq", "locked" if service.endswith(".lock") else "unlocked"))
    elif domain == "cover":
        if service.endswith(".open_cover"):
            checks.append(_state("in", ("open", "opening")))
        elif service.endswith(".close_cover"):
            checks.append(_state("in", ("closed", "closing")))
        else:
            return None
    else:
        # media_player / vacuum / button / script / scene …：判不了就不判
        return None
    return checks or None


def matches(state, checks):
    """回查：现在的状态是不是已经对上了。"""
    if state is None or not checks:
        return False
    attrs = state.attributes or {}
    for c in checks:
        cur = state.state if c["attr"] is None else attrs.get(c["attr"])
        op = c["op"]
        if op == "eq":
            if cur != c["value"]:
                return False
        elif op == "ne":
            if cur == c["value"]:
                return False
        elif op == "in":
            if cur not in c["value"]:
                return False
        elif op == "near":
            if not isinstance(cur, (int, float)):
                return False
            if abs(float(cur) - float(c["value"])) > c["tol"]:
                return False
        elif op == "changed":
            # 取不到原值（第一次就没这个属性）就别拿它判失败
            if c.get("was") is not None and cur == c["was"]:
                return False
    return True


def confirm_text(domain, verb, value, state):
    """补一句给用户的反馈。"""
    if verb == VERB_ON:
        return "好的，开了"
    if verb == VERB_START:
        return "好的，启动了"
    if verb == VERB_OFF:
        return "好的，关了"
    if verb == VERB_TEMP and value:
        return "好的，调到%s度" % value
    if verb == VERB_UP:
        return "好的，调高了"
    if verb == VERB_DOWN:
        return "好的，调低了"
    if verb == VERB_PAUSE:
        return "好的，暂停"
    if verb == VERB_DOCK:
        return "好的，回充"
    if verb == VERB_BRIGHT and value:
        return "好的，亮度%s" % value
    if verb == VERB_BRIGHT_UP:
        return "好的，亮一点"
    if verb == VERB_BRIGHT_DOWN:
        return "好的，暗一点"
    if verb == VERB_BRIGHT_MAX:
        return "好的，最亮"
    if verb == VERB_BRIGHT_MIN:
        return "好的，最暗"
    if verb == VERB_COLOR_TEMP and value:
        return "好的，%s" % ("暖光" if int(value) < 3500 else "白光")
    if verb == VERB_COLOR and value:
        return "好的，换成%s" % {"red": "红色", "blue": "蓝色", "green": "绿色",
                                 "yellow": "黄色", "purple": "紫色", "orange": "橙色",
                                 "pink": "粉色", "cyan": "青色", "white": "白色"}.get(value, "该颜色")
    if verb == VERB_MODE and value:
        return {"cool": "好的，制冷", "heat": "好的，制热", "dry": "好的，除湿",
                "fan_only": "好的，送风", "auto": "好的，自动"}.get(value, "好的")
    return "好的"


ACK_TEXT = "好的"


def ack_text():
    """先应一声。用户要的是「听见了」，不是等结果。

    极短是有意的：它同时负责把小爱那句错话顶掉，说长了既慢又挡着我们自己。
    """
    return ACK_TEXT


def done_text(domain, verb, value, state):
    """回查确认之后的那半句 —— 前面已经说过「好的」，这里不重复。

    「好的，开了」拆成「好的」+「开了」两段播，是为了让回应尽早出口：
    压住小爱那 0.6 秒之后先说「好的」，查完结果再说「开了」。
    """
    text = confirm_text(domain, verb, value, state)
    if text.startswith("好的，"):
        return text[3:]
    if text == "好的":
        return ""
    return text


def fail_text(name, kind="timeout"):
    """失败时说的那句。

    「没响应」和「没动」分开：前者是服务调用当场就报错了（设备离线、
    集成内部异常），后者是命令发出去了、等到回查上限状态还是不对。
    以前一律说「没响应」，用户分不清是没收到还是收到了没做。
    """
    return "%s没响应" % name if kind == "error" else "%s没动" % name


_ASK_WORD = {VERB_ON: "打开", VERB_START: "启动", VERB_OFF: "关闭"}


def ask_text(verb, name):
    """二次确认问的那一句。

    动词必须跟着原话走：说「打开洗衣机」就问「确定要打开洗衣机吗」，
    说「启动洗衣机」才问「确定要启动」。以前一律问「启动」，用户答完还真给启动了。
    """
    word = _ASK_WORD.get(verb, "操作")
    return "确定要%s%s吗？要%s，就再说一遍刚才那句" % (word, name, word)
