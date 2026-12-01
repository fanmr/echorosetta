"""通用控制：文本 → 找实体 → 生成服务调用。

设计原则（用户要求「尽量用通用的控制方式」）：
  · 不写死具体设备，只按 **domain** 派生服务调用（light/switch/climate/vacuum/...）
  · 设备靠 **区域名 + friendly_name 最长匹配** 识别，加实体就能用，不用改代码
  · 归属（米家 / 非米家）由界面决定，这里只读结果
"""

import re

# 这些平台的实体认为是"米家的"，小爱自己能控，HA 不动
# 分两档：确定是米家的，在配置界面里直接从「可接管实体」列表里排掉，用户不用自己筛；
# switch_as_x 只是 Switch as X 包装器，包着米家插座的居多、也可能包别的东西，留着让用户复核
MI_HARD_PLATFORMS = ("xiaomi_home", "xiaomi_miio", "miio", "xiaomi_miot")
MI_PLATFORMS = MI_HARD_PLATFORMS + ("switch_as_x",)

VERB_ON = "on"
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
    if any(w in t for w in ("打开", "开启", "启动", "开始", "开一下")) or "开" in t:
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
    if any(w in t for w in ("打开", "开启", "启动", "开始", "开一下")) or "开" in t:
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


def match_entity(hass, text, candidates):
    """在候选实体里找被提到的那个。

    同时用「friendly_name」和「区域名 + friendly_name」两种叫法，
    最长匹配优先 —— 家里十几条「灯带」时，说「客厅灯带」才能区分开。
    """
    from homeassistant.helpers import area_registry as ar
    from homeassistant.helpers import entity_registry as er

    t = normalize(text)
    ent_reg = er.async_get(hass)
    area_reg = ar.async_get(hass)

    best, best_len = None, 0
    for eid in candidates:
        state = hass.states.get(eid)
        name = ((state.attributes.get("friendly_name") if state else "") or "").replace(" ", "")
        names = {name} if name else set()
        entry = ent_reg.async_get(eid)
        if entry and getattr(entry, "area_id", None):
            area = area_reg.async_get_area(entry.area_id)
            if area and area.name:
                names.add(area.name.replace(" ", "") + name)
            # 实体号里也可能带房间（ke_ting_...），让「区域名」单独也能指代
            if area and area.name:
                names.add(area.name.replace(" ", ""))
        for cand in names:
            if cand and len(cand) >= 2 and cand in t and len(cand) > best_len:
                best, best_len = eid, len(cand)
    return best


def plan(domain, verb, value, state):
    """按 domain 生成 (service, data)。返回 None 表示这个域不支持该动作。"""
    attrs = state.attributes if state else {}
    if domain in ("light", "switch", "fan", "input_boolean", "humidifier"):
        if verb == VERB_ON:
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
        if verb == VERB_ON:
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
        if verb == VERB_ON:
            return "vacuum.start", {}
        if verb in (VERB_OFF, VERB_DOCK):
            return "vacuum.return_to_base", {}
        if verb == VERB_PAUSE:
            return "vacuum.pause", {}
    if domain == "cover":
        if verb == VERB_ON:
            return "cover.open_cover", {}
        if verb == VERB_OFF:
            return "cover.close_cover", {}
        if verb == VERB_PAUSE:
            return "cover.stop_cover", {}
    if domain == "media_player":
        if verb in (VERB_ON, VERB_PLAY):
            return "media_player.media_play", {}
        if verb in (VERB_OFF, VERB_PAUSE):
            return "media_player.media_pause", {}
    if domain == "water_heater":
        if verb == VERB_ON:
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


def confirm_text(domain, verb, value, state):
    """补一句给用户的反馈。"""
    if verb == VERB_ON:
        return "好的，开了"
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
