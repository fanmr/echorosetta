"""名字匹配与音箱配对的回归测试：不装 HA，纯标准库 + 桩。

用 NAS 上那套真实实体名和实测的 ASR 文本当用例 —— 小爱把「复式」听成「富士」、
把「洗干」听成「树干」，这些都是踩过的坑，改匹配逻辑前先跑一遍。

跑法：python scripts/test_match.py
"""

import asyncio
import pathlib
import sys
import types

import voluptuous as vol

# ---------- 桩：homeassistant ----------


def mod(name, **attrs):
    m = types.ModuleType(name)
    for k, v in attrs.items():
        setattr(m, k, v)
    sys.modules[name] = m
    return m


class _Base:
    pass


class _Flow(_Base):
    def __init_subclass__(cls, **kw):
        super().__init_subclass__()

    # HA 的流程方法，桩里只要不抛错、能把参数带回来
    def async_show_menu(self, **kw):
        return ("menu", kw)

    def async_show_form(self, **kw):
        return ("form", kw)

    def async_abort(self, **kw):
        return ("abort", kw)

    def async_create_entry(self, **kw):
        return ("create", kw)


mod("homeassistant")
mod("homeassistant.core", HomeAssistant=_Base, ServiceCall=_Base, callback=lambda f: f)
mod("homeassistant.config_entries", ConfigEntry=_Base, ConfigFlow=_Flow, OptionsFlow=_Flow)
mod("homeassistant.components")
mod("homeassistant.components.webhook",
    async_register=lambda *a, **k: None,
    async_unregister=lambda *a, **k: None,
    async_generate_id=lambda: "wh")
helpers = mod("homeassistant.helpers")
mod("homeassistant.helpers.config_validation", string=str)
mod("homeassistant.helpers.network", get_url=lambda *a, **k: "http://ha.local")
# 回执用 aiohttp 往采集器 POST；测试里传 tr=None 不会真发，但 import 得过得去
mod("aiohttp", ClientTimeout=lambda *a, **k: None)
mod("homeassistant.helpers.aiohttp_client", async_get_clientsession=lambda hass: None)


class _Store:
    """压音量状态落盘用的 Store 桩：内存里存一份就够。"""

    def __init__(self, hass, version, key):
        self.hass, self.key = hass, key
        self._data = (getattr(hass, "_store_data", None) or {}).get(key)

    async def async_load(self):
        return self._data

    async def async_save(self, data):
        self._data = data
        store = getattr(self.hass, "_store_data", None)
        if store is None:
            store = {}
            self.hass._store_data = store
        store[self.key] = data


mod("homeassistant.helpers.storage", Store=_Store)


class _Cfg:
    def __init__(self, **kw):
        self.__dict__.update(kw)


class _Selector(vol.Marker):
    """HA 的 selector 继承 vol.Marker；桩里也得这样，vol.Schema 才编得过。"""

    def __init__(self, *a, **k):
        pass

    def __call__(self, value):
        return value


mod("homeassistant.helpers.selector",
    EntitySelector=_Selector, EntitySelectorConfig=_Cfg,
    TextSelector=_Selector, TextSelectorConfig=_Cfg,
    NumberSelector=_Selector, NumberSelectorConfig=_Cfg,
    NumberSelectorMode=types.SimpleNamespace(BOX="box"),
    BooleanSelector=_Selector)

# ---------- 假注册表 ----------


class Entry:
    def __init__(self, eid, name=None, area=None, device=None, platform="demo"):
        self.entity_id = eid
        self.original_name = name
        self.name = None
        self.area_id = area
        self.device_id = device
        self.domain = eid.split(".", 1)[0]
        self.disabled_by = None
        self.platform = platform
        self.entity_category = None


class Area:
    def __init__(self, name):
        self.name = name


class Dev:
    def __init__(self, name):
        self.name = name


class Reg:
    def __init__(self, items):
        self._items = {x.entity_id: x for x in items}
        self.entities = self._items

    def async_get(self, eid):
        return self._items.get(eid)


class Hass:
    def __init__(self, states, ents, areas=None, devs=None):
        self.states = types.SimpleNamespace(
            get=lambda e: states.get(e),
            # 全屋再匹配一次（判断「米家 / 未纳入接管」）要用到这两个
            async_entity_ids=lambda domain=None: [
                e for e in states if not domain or e.startswith(domain + ".")],
            async_all=lambda domain=None: [
                states[e] for e in states if not domain or e.startswith(domain + ".")],
        )
        self.data = {}
        self.config = types.SimpleNamespace()
        self._er = Reg(ents)
        self._areas = {k: Area(v) for k, v in (areas or {}).items()}
        self._devs = {k: Dev(v) for k, v in (devs or {}).items()}

        # 注意：这些闭包必须绑到 self，不要绑模块级的 hass ——
        # 否则第二个 Hass 实例看到的还是第一个的注册表（跨实例测试会假通过）
        me = self

        class AR:
            def async_get_area(_s, aid):
                return me._areas.get(aid)

        class DR:
            def async_get(_s, did):
                return me._devs.get(did)

        mod("homeassistant.helpers.entity_registry", async_get=lambda h: me._er)
        mod("homeassistant.helpers.area_registry", async_get=lambda h: AR())
        mod("homeassistant.helpers.device_registry", async_get=lambda h: DR())
        helpers.entity_registry = sys.modules["homeassistant.helpers.entity_registry"]
        helpers.area_registry = sys.modules["homeassistant.helpers.area_registry"]
        helpers.device_registry = sys.modules["homeassistant.helpers.device_registry"]


class State:
    def __init__(self, eid, friendly, **attrs):
        self.entity_id = eid
        self.state = "off"
        self.attributes = {"friendly_name": friendly, **attrs}


# ---------- 真实实体（照 NAS 上的注册表抄） ----------
VAC = "vacuum.sao_di_ji"
AC = "climate.bei_wo_bei_wo_kong_diao"
WASH_DRY = "switch.xi_gan_yi_ti_ji_dian_yuan"                     # 洗干一体机电源
WASH_DRY_STOP = "switch.xi_gan_yi_ti_ji_qi_ting"                  # 洗干一体机启停
DUPLEX = "switch.fu_shi_gun_tong_xi_yi_ji_xi_yi_ji_dian_yuan"     # 复式洗衣机电源
DUPLEX_STOP = "switch.fu_shi_gun_tong_xi_yi_ji_qi_ting"           # 复式洗衣机启停
SPK = "media_player.xiaomi_cn_1177303034_l17a"
SPK_NB = "media_player.xiaomi_cn_586301960_l05c"                   # 北卧音箱（L05C）
TV = "media_player.dian_shi"                                       # 电视：没勾进接管清单
NOTIFY = "notify.xiaomi_cn_1177303034_l17a_play_text_a_7_3"
NOTIFY_NB = "notify.xiaomi_cn_586301960_l05c_play_text_a_5_3"

CANDIDATES = [VAC, AC, WASH_DRY, DUPLEX]

ents = [
    Entry(VAC, "扫地机", None, "d-vac"),
    Entry(AC, "空调", "a-beiwo", "d-ac"),
    Entry(WASH_DRY, "电源", "a-bath", "d-washdry"),
    Entry(WASH_DRY_STOP, "启停", "a-bath", "d-washdry"),
    Entry(DUPLEX, "主洗筒电源", "a-bath", "d-duplex"),
    Entry(DUPLEX_STOP, "启停", "a-bath", "d-duplex"),
    Entry(SPK, "音箱", "a-living", "d-spk"),
    Entry(NOTIFY, "播放文本", "a-living", "d-spk"),
    Entry(SPK_NB, "音箱", "a-beiwo", "d-spk-nb"),
    Entry(NOTIFY_NB, "播放文本", "a-beiwo", "d-spk-nb"),
    Entry(TV, "电视", "a-living", "d-tv"),
]
devs = {"d-vac": "扫地机", "d-ac": "空调", "d-washdry": "洗干一体机",
        "d-duplex": "复式滚筒洗衣机", "d-spk": "客厅音箱",
        "d-spk-nb": "北卧音箱", "d-tv": "电视"}
areas = {"a-beiwo": "北卧", "a-bath": "卫生间", "a-living": "客厅"}

states = {
    VAC: State(VAC, "地宝", battery_level=80),
    AC: State(AC, "空调", min_temp=16, max_temp=30, temperature=26, hvac_mode="off"),
    WASH_DRY: State(WASH_DRY, "洗干一体机电源"),
    WASH_DRY_STOP: State(WASH_DRY_STOP, "洗干一体机启停"),
    DUPLEX: State(DUPLEX, "复式洗衣机电源"),
    DUPLEX_STOP: State(DUPLEX, "复式洗衣机启停"),
    SPK: State(SPK, "客厅音箱 音箱"),
    SPK_NB: State(SPK_NB, "北卧音箱 音箱"),
    TV: State(TV, "电视"),
}

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "custom_components"))
import importlib  # noqa: E402

pkg = types.ModuleType("cc")
pkg.__path__ = [str(ROOT / "custom_components" / "echorosetta")]
sys.modules["cc"] = pkg
control = importlib.import_module("cc.control")
init = importlib.import_module("cc.__init__")
cf = importlib.import_module("cc.config_flow")

hass = Hass(states, ents, areas, devs)

ok, bad = [], []


def check(label, cond, detail=""):
    (ok if cond else bad).append(label)
    print(("  ✓ " if cond else "  ✗ ") + label + ("" if cond else "  <<< " + str(detail)))


print("\n== 名字匹配 ==")


def m(text, cands=CANDIDATES, aliases=None):
    eid, rivals = control.match_entity_ex(hass, text, cands, aliases)
    return eid, [n for _, n in rivals]


eid, rivals = m("打开富士洗衣机")
check("「打开富士洗衣机」→ 复式洗衣机（富士=复式，同音）", eid == DUPLEX, (eid, rivals))

eid, rivals = m("打开树干洗衣机")
check("「打开树干洗衣机」→ 洗干一体机（树干=速干/洗干，剥掉「洗衣机」才分得开）",
      eid == WASH_DRY and not rivals, (eid, rivals))

eid, rivals = m("打开速干洗衣机")
check("「打开速干洗衣机」→ 洗干一体机", eid == WASH_DRY and not rivals, (eid, rivals))

eid, rivals = m("打开大洗衣机")
check("「打开大洗衣机」两台一样像 → 反问（区别词也不像，别瞎猜）",
      eid is None and len(rivals) == 2, (eid, rivals))

check("反问后答「树干洗衣机」也能认出洗干一体机",
      control.match_choice(hass, "树干洗衣机",
                           [(WASH_DRY, "洗干一体机"), (DUPLEX, "复式滚筒洗衣机")])
      == WASH_DRY)
check("反问后答「洗衣机」两边都沾 → 不瞎猜",
      control.match_choice(hass, "洗衣机",
                           [(WASH_DRY, "洗干一体机"), (DUPLEX, "复式滚筒洗衣机")])
      is None)

eid, rivals = m("打开复式洗衣机")
check("「打开复式洗衣机」→ 复式洗衣机", eid == DUPLEX, (eid, rivals))

eid, rivals = m("打开洗衣机")
check("「打开洗衣机」→ 复式洗衣机（名字里就有这个词）", eid == DUPLEX, (eid, rivals))

eid, rivals = m("打开北卧空调")
check("「打开北卧空调」→ 空调", eid == AC, (eid, rivals))

eid, rivals = m("打开空调的", [AC])
check("「打开空调的」→ 空调（去『的』）", eid == AC, (eid, rivals))

eid, rivals = m("打开地宝")
check("「打开地宝」→ 扫地机", eid == VAC, (eid, rivals))

eid, rivals = m("打开洗干")
check("「打开洗干」→ 洗干一体机", eid == WASH_DRY, (eid, rivals))

eid, rivals = m("打开树筒", set(), None)  # 空候选
check("没有候选 → 没结果", eid is None and not rivals, (eid, rivals))

eid, rivals = m("今天天气怎么样")
check("闲聊不认成设备", eid is None and not rivals, (eid, rivals))

eid, rivals = m("打开洗干洗衣机")
check("「打开洗干洗衣机」→ 洗干一体机", eid == WASH_DRY, (eid, rivals))

# 同设备两实体（电源 / 启停）
eid, rivals = m("打开复式洗衣机的启停", [DUPLEX, DUPLEX_STOP])
check("同设备的电源/启停 → 说「启停」选启停", eid == DUPLEX_STOP, (eid, rivals))
eid, rivals = m("打开复式洗衣机", [DUPLEX, DUPLEX_STOP])
check("同设备的电源/启停 → 不说就选电源", eid == DUPLEX, (eid, rivals))

# 别名
eid, rivals = m("打开小复", CANDIDATES, {DUPLEX: ["小复", "洗衣机二号"]})
check("别名优先认", eid == DUPLEX, (eid, rivals))

print("\n== 音箱配对（跨房间不串台）==")
pick = init._pick_entity
check("北卧说话 + 只勾了客厅 → 自动配到北卧", pick(hass, [SPK], "北卧音箱") == SPK_NB)
check("客厅说话 + 只勾了客厅 → 客厅", pick(hass, [SPK], "客厅音箱") == SPK)
check("两台都勾了 → 按名字取北卧", pick(hass, [SPK, SPK_NB], "北卧音箱") == SPK_NB)
check("老采集器不报设备名 → 用那一台", pick(hass, [SPK], "") == SPK)
check("一台都没勾 → 也按名字自动配", pick(hass, [], "客厅音箱") == SPK)

# 换一套实体：这次 HA 里真的没有北卧音箱
plain = [e for e in ents if e.entity_id not in (SPK_NB, NOTIFY_NB)]
hass_plain = Hass(states, plain, areas, devs)
check("HA 里也没有这台 → 不吭声", pick(hass_plain, [SPK], "北卧音箱") is None)

print("\n== 端到端：北卧说话，不该客厅「好的」==")


class Bus:
    def __init__(self):
        self.events = []

    def async_fire(self, ev, data=None):
        self.events.append((ev, data or {}))


class Services:
    def __init__(self):
        self.calls = []

    async def async_call(self, dom, svc, data=None, blocking=False):
        self.calls.append((dom + "." + svc, data))


class Entry2:
    def __init__(self, data):
        self.data = data
        self.options = {}
        self.entry_id = "e1"


async def run(query, device, speakers, entry_data=None):
    h = Hass(states, ents, areas, devs)
    h.bus = Bus()
    h.services = Services()

    def create_task(coro):
        return asyncio.ensure_future(coro)

    h.async_create_task = create_task
    data = {"entities": CANDIDATES, "speakers": speakers, "verify_delay": 0,
            "confirm_entities": [], "enabled": True}
    data.update(entry_data or {})
    entry = Entry2(data)
    await init._handle(h, entry, {"query": query,
                                  "device": {"name": device}, "rid": "r" + query})
    h.entry = entry
    return h


h = asyncio.run(run("打开北卧空调", "北卧音箱", [SPK]))
said = [c for c in h.services.calls if c[0].startswith("notify.")]
paused = [c for c in h.services.calls if c[0] == "media_player.media_pause"]
acted = [c for c in h.services.calls if c[0] == "climate.turn_on"]
check("动作照常执行", bool(acted), h.services.calls)
check("北卧没勾 → 停的是北卧", bool(paused) and paused[0][1]["entity_id"] == SPK_NB,
      h.services.calls)
check("北卧没勾 → 补句走北卧的 play_text",
      bool(said) and said[0][1]["entity_id"] == NOTIFY_NB, h.services.calls)
check("客厅一句话都没动", not any(SPK in str(c[1]) for c in h.services.calls),
      h.services.calls)

# 两只都听到同一句：第二台只停嘴，不重复执行、不重复补句
before = len(h.services.calls)
asyncio.run(init._handle(h, h.entry, {"query": "打开北卧空调",
                                      "device": {"name": "客厅音箱"}, "rid": "r-late"}))
late = h.services.calls[before:]
check("第二台同句 → 也只停嘴", any(c[0] == "media_player.media_pause" for c in late), late)
check("第二台同句 → 不再执行动作", not any(c[0] == "climate.turn_on" for c in late), late)
check("第二台同句 → 不再补一句", not any(c[0].startswith("notify.") for c in late), late)

h = asyncio.run(run("打开北卧空调", "客厅音箱", [SPK]))
paused = [c for c in h.services.calls if c[0] == "media_player.media_pause"]
check("客厅说话 → 停客厅", bool(paused) and paused[0][1]["entity_id"] == SPK,
      h.services.calls)

h = asyncio.run(run("打开大洗衣机", "客厅音箱", [SPK]))
check("两台一样像 → 反问，且不执行", not any(
    c[0].startswith("switch.") for c in h.services.calls), h.services.calls)
check("反问后 8 秒内另一台同句只停嘴（不再问一遍）",
      bool((h.data.get("echorosetta") or {}).get("e1", {}).get("recent_queries")), h.data)

h = asyncio.run(run("启动洗干", "客厅音箱", [SPK], {"confirm_entities": [WASH_DRY]}))
pend = (h.data.get("echorosetta") or {}).get("e1", {}).get("pending")
check("二次确认仍然生效（启动洗干 → 先问）", bool(pend), h.data)

print("\n== 二次确认：小爱只记「有意图的话」==")


async def seq(pairs, entry_data=None):
    """同一台 HA 里连着喂几句话：pending 要跨句才测得出来。"""
    h = Hass(states, ents, areas, devs)
    h.bus = Bus()
    h.services = Services()
    h.async_create_task = lambda coro: asyncio.ensure_future(coro)
    data = {"entities": CANDIDATES, "speakers": [SPK], "verify_delay": 0,
            "confirm_entities": [WASH_DRY, DUPLEX], "enabled": True}
    data.update(entry_data or {})
    entry = Entry2(data)
    for i, (q, dev) in enumerate(pairs):
        await init._handle(h, entry, {"query": q, "device": {"name": dev}, "rid": "x%d" % i})
    h.entry = entry
    return h


def acts(h):
    return [c[0] for c in h.services.calls if c[0].startswith("switch.")]


def pend_of(h):
    return (h.data.get("echorosetta") or {}).get("e1", {}).get("pending")


# 北卧不支持连续对话：用户必须再喊一次唤醒词。小爱会把「小爱同学」单独记一条
# （实测答案「嗯，你说」），这条以前一到就把 pending 清了，接着说的原话没人接。
h = asyncio.run(seq([("启动洗干", "北卧音箱"),
                     ("小爱同学", "北卧音箱"),
                     ("启动洗干", "北卧音箱")]))
check("喊唤醒词没把待确认作废", bool(acts(h)), acts(h))
check("再说一遍原话就执行", len(acts(h)) >= 1, acts(h))

# 支持连续对话的音箱：直接答「好的」也认（小爱偶尔会把它记下来）
h = asyncio.run(seq([("启动洗干", "客厅音箱"), ("好的", "客厅音箱")]))
check("「好的」也能确认", bool(acts(h)), acts(h))

# 另一台也听到了同一句 —— 那是回声，不能当成第二次确认
h = asyncio.run(seq([("启动洗干", "客厅音箱"), ("启动洗干", "北卧音箱")]))
check("另一台的同句不算确认", not acts(h), acts(h))
check("另一台的同句也不清 pending", bool(pend_of(h)), pend_of(h))

# 换了措辞、还是同一台设备同一个动作 → 算同意
h = asyncio.run(seq([("启动富士洗衣机", "客厅音箱"), ("启动复式洗衣机", "客厅音箱")]))
check("换措辞重复同一动作也能确认", bool(acts(h)), (acts(h), pend_of(h)))

# 换了别的设备 → 之前那条作废，之后一句「好的」不能把洗衣机启动起来
h = asyncio.run(seq([("启动洗干", "客厅音箱"),
                     ("打开北卧空调", "客厅音箱"),
                     ("好的", "客厅音箱")]))
check("换指令后 pending 作废", not pend_of(h), pend_of(h))
check("之后一句「好的」不会启动洗衣机", not acts(h), acts(h))

print("\n== 反问「要 A，还是 B」：答名字也算 ==")


def said(h):
    return [c[1].get("message") for c in h.services.calls if c[0].startswith("notify.")]


# 实测 12-06：问「要复式滚筒洗衣机，还是洗干一体机」，用户答「洗干」
h = asyncio.run(seq([("打开大洗衣机", "客厅音箱"), ("洗干", "客厅音箱")],
                    {"confirm_entities": []}))
check("答「洗干」→ 真的开了洗干一体机",
      any(c[0] == "switch.turn_on" and c[1].get("entity_id") == WASH_DRY
          for c in h.services.calls), h.services.calls)
check("答完名字就清掉待挑选",
      not (h.data["echorosetta"]["e1"].get("pending_choice")),
      h.data.get("echorosetta"))

# 反问后答「速干」（小爱把「洗干」听成「速干」）也要认出来
h = asyncio.run(seq([("打开大洗衣机", "客厅音箱"), ("速干", "客厅音箱")],
                    {"confirm_entities": []}))
check("答「速干」（听错）也能认出洗干一体机",
      any(c[0] == "switch.turn_on" and c[1].get("entity_id") == WASH_DRY
          for c in h.services.calls), h.services.calls)

# 答「复式」→ 另一台
h = asyncio.run(seq([("打开大洗衣机", "客厅音箱"), ("复式", "客厅音箱")],
                    {"confirm_entities": []}))
check("答「复式」→ 开复式滚筒洗衣机",
      any(c[0] == "switch.turn_on" and c[1].get("entity_id") == DUPLEX
          for c in h.services.calls), h.services.calls)

# 「后者」按问话顺序取第二个
h = asyncio.run(seq([("打开大洗衣机", "客厅音箱")], {"confirm_entities": []}))
opts = (h.data["echorosetta"]["e1"].get("pending_choice") or {}).get("options") or []
asyncio.run(init._handle(h, h.entry, {"query": "后者", "device": {"name": "客厅音箱"},
                                      "rid": "ord"}))
check("「后者」→ 问话里的第二台",
      len(opts) == 2 and any(c[0] == "switch.turn_on" and c[1].get("entity_id") == opts[1][0]
                             for c in h.services.calls), (opts, h.services.calls))

# 答「洗衣机」两边都沾 → 再问一遍，不动手
h = asyncio.run(seq([("打开大洗衣机", "客厅音箱"), ("洗衣机", "客厅音箱")],
                    {"confirm_entities": []}))
check("两边都沾 → 不瞎猜、不执行",
      not any(c[0].startswith("switch.") for c in h.services.calls), h.services.calls)
check("两边都沾 → 再问一遍", any("还是" in (m or "") for m in said(h)), said(h))
check("再问一遍后仍等着回答",
      bool(h.data["echorosetta"]["e1"].get("pending_choice")), h.data.get("echorosetta"))

# 答「好的」这种压根不是选项的话 → 明确说没听清
h = asyncio.run(seq([("打开大洗衣机", "客厅音箱"), ("好的", "客厅音箱")],
                    {"confirm_entities": []}))
check("答非选项 → 说没听清", any("没听清" in (m or "") for m in said(h)), said(h))
check("答非选项 → 不动手", not any(c[0].startswith("switch.") for c in h.services.calls),
      h.services.calls)

# 两台都听到同一句答复：只能执行一次
h = asyncio.run(seq([("打开大洗衣机", "客厅音箱"), ("洗干", "客厅音箱"),
                     ("洗干", "北卧音箱")], {"confirm_entities": []}))
acts2 = [c for c in h.services.calls if c[0] == "switch.turn_on"]
check("两台听到同一句答复 → 只执行一次", len(acts2) == 1, h.services.calls)

# 挑的是要二次确认的设备、且说的是「启动」→ 仍然先问，不直接开
h = asyncio.run(seq([("启动树干洗衣机", "客厅音箱"), ("洗干", "客厅音箱")]))
check("挑中的设备要二次确认 → 先问不执行",
      not any(c[0].startswith("switch.") for c in h.services.calls), h.services.calls)
check("挑中的设备要二次确认 → 问的是启动",
      any("确定要启动" in (m or "") for m in said(h)), said(h))
check("待确认已换成那台设备（启停键）",
      (h.data["echorosetta"]["e1"].get("pending") or {}).get("entity_id") == WASH_DRY_STOP,
      h.data.get("echorosetta"))

# 挑到一半改说别的指令 → 正常执行，待挑选作废
h = asyncio.run(seq([("打开大洗衣机", "客厅音箱"), ("打开北卧空调", "客厅音箱")],
                    {"confirm_entities": []}))
check("换指令 → 待挑选作废",
      not h.data["echorosetta"]["e1"].get("pending_choice"), h.data.get("echorosetta"))
check("换指令 → 空调照常开",
      any(c[0] == "climate.turn_on" for c in h.services.calls), h.services.calls)

print("\n== 打开 ≠ 启动：说干嘛就干嘛 ==")


def acts_e(h):
    return [c[1].get("entity_id") for c in h.services.calls if c[0].startswith("switch.")]


check("「打开洗衣机」是打开，不是启动",
      control.extract_verb("打开洗衣机", "switch")[0] == control.VERB_ON,
      control.extract_verb("打开洗衣机", "switch"))
check("「启动洗衣机」才是启动",
      control.extract_verb("启动洗衣机", "switch")[0] == control.VERB_START)
check("「开始洗」也是启动",
      control.extract_verb("开始洗衣服", "switch")[0] == control.VERB_START)
check("「关闭洗衣机」仍是关",
      control.extract_verb("关闭洗衣机", "switch")[0] == control.VERB_OFF)
check("问句跟着原话走（打开）",
      control.ask_text(control.VERB_ON, "洗衣机").startswith("确定要打开洗衣机吗"))
check("问句跟着原话走（启动）",
      control.ask_text(control.VERB_START, "洗衣机").startswith("确定要启动洗衣机吗"))
check("补句跟着动作走（打开）",
      control.confirm_text("switch", control.VERB_ON, None, states[WASH_DRY]) == "好的，开了")
check("补句跟着动作走（启动）",
      control.confirm_text("switch", control.VERB_START, None, states[WASH_DRY]) == "好的，启动了")
check("plan 认「启动」（开关）",
      control.plan("switch", control.VERB_START, None, states[WASH_DRY_STOP])
      == ("switch.turn_on", {}))
check("plan 认「启动」（灯也能开）",
      control.plan("light", control.VERB_START, None, State("light.x", "灯"))[0]
      == "light.turn_on")

# 说「打开洗衣机」：不问，只开电源，别顺手去按启停
h = asyncio.run(run("打开洗干", "客厅音箱", [SPK], {"confirm_entities": [WASH_DRY]}))
check("打开洗衣机 → 不问", not pend_of(h), h.data.get("echorosetta"))
check("打开洗衣机 → 只开电源",
      acts_e(h) == [WASH_DRY], acts_e(h))
check("打开洗衣机 → 补的是「开了」", "好的，开了" in said(h), said(h))

# 说「启动洗衣机」：问，确认后先开电源、再按启停
h = asyncio.run(seq([("启动洗干", "客厅音箱")]))
check("启动洗衣机 → 先问，不动手", bool(pend_of(h)) and not acts(h), (pend_of(h), acts(h)))
check("启动的待确认落在启停键上",
      (pend_of(h) or {}).get("entity_id") == WASH_DRY_STOP, pend_of(h))
check("问句是「确定要启动…」",
      any("确定要启动洗干一体机吗" in (m or "") for m in said(h)), said(h))

h = asyncio.run(seq([("启动洗干", "客厅音箱"), ("启动洗干", "客厅音箱")]))
check("确认后先开电源、再按启停", acts_e(h) == [WASH_DRY, WASH_DRY_STOP], acts_e(h))

# 说「关闭洗衣机」：机器没在洗（待机 / 已关）就不问了 —— 关它不会打断任何事，
# 再问一句纯属添乱。只关，不顺手开别的。
h = asyncio.run(seq([("关闭洗干", "客厅音箱")]))
check("机器待机 → 关闭不再问", not pend_of(h), pend_of(h))
check("机器待机 → 直接关", acts(h) == ["switch.turn_off"], acts(h))

# 机器正在洗：照旧问；答完只发关闭
states[WASH_DRY_STOP].state = "on"
try:
    h = asyncio.run(seq([("关闭洗干", "客厅音箱")]))
    check("正在洗 → 关闭仍要确认", bool(pend_of(h)) and not acts(h), (pend_of(h), acts(h)))
    check("关闭的问句是「确定要关闭…」",
          any("确定要关闭" in (m or "") for m in said(h)), said(h))
    h = asyncio.run(seq([("关闭洗干", "客厅音箱"), ("关闭洗干", "客厅音箱")]))
    check("确认后只发关闭", acts(h) == ["switch.turn_off"], acts(h))
finally:
    states[WASH_DRY_STOP].state = "off"

# 清单里只填「启停」，说启动照样要确认（按设备比，不按单个实体比）
h = asyncio.run(seq([("启动洗干", "客厅音箱")], {"confirm_entities": [WASH_DRY_STOP]}))
check("清单只填启停 → 启动仍要确认", bool(pend_of(h)) and not acts(h), pend_of(h))

# 不在清单里：说启动就直接启动（先电源、后启停）
h = asyncio.run(seq([("启动洗干", "客厅音箱")], {"confirm_entities": []}))
check("不确认的设备 → 启动直接执行", acts_e(h) == [WASH_DRY, WASH_DRY_STOP], acts_e(h))

print("\n== 「关闭」时机器到底在不在洗 ==")

# 单独一套夹具：给复式洗衣机配一个「运行状态」sensor（NAS 上真有这个实体，
# 美的 running_status：off/standby/start/pause/end/fault/delay）
# 复式机有两个筒（下筒洗衣 db、上筒烘干 dc），各有一个运行状态
RUN_SENSOR = "sensor.fu_shi_gun_tong_xi_yi_ji_yun_xing_zhuang_tai"
DRY_SENSOR = "sensor.fu_shi_gun_tong_xi_yi_ji_hong_gan_tong_yun_xing_zhuang_tai"
ents_run = ents + [Entry(RUN_SENSOR, "运行状态", "a-bath", "d-duplex"),
                   Entry(DRY_SENSOR, "烘干筒运行状态", "a-bath", "d-duplex")]
states_run = dict(states)
states_run[RUN_SENSOR] = State(RUN_SENSOR, "复式滚筒洗衣机 运行状态")
states_run[DRY_SENSOR] = State(DRY_SENSOR, "复式滚筒洗衣机 烘干筒运行状态")
h_run = Hass(states_run, ents_run, areas, devs)


def is_running(sensor="standby", stop="off", dry=None):
    """两个筒默认同一个状态，测双筒时再单独给 dry。"""
    states_run[RUN_SENSOR].state = sensor
    states_run[DRY_SENSOR].state = sensor if dry is None else dry
    states_run[DUPLEX_STOP].state = stop
    return init._is_running(h_run, DUPLEX)


check("待机 + 启停关 → 没在洗",
      is_running("standby", "off") is False, is_running("standby", "off"))
check("关机 / 已结束 → 没在洗",
      is_running("off", "off") is False and is_running("end", "off") is False,
      (is_running("off", "off"), is_running("end", "off")))
check("正在洗 → 在洗", is_running("start", "off") is True, is_running("start", "off"))
check("暂停中也当在洗（关掉会丢一缸水）",
      is_running("pause", "off") is True, is_running("pause", "off"))
check("预约中也当在洗（关掉会取消预约）",
      is_running("delay", "off") is True, is_running("delay", "off"))
check("故障也当在洗（说不准就别动）",
      is_running("fault", "off") is True, is_running("fault", "off"))
check("读不到运行状态 → 说不准（照旧问）",
      is_running("unavailable", "off") is None, is_running("unavailable", "off"))
check("两个旁证有一个说在洗就算在洗",
      is_running("standby", "on") is True, is_running("standby", "on"))
check("双筒：一个筒在洗就算在洗",
      is_running("standby", "off", dry="start") is True,
      is_running("standby", "off", dry="start"))
check("双筒：一个读不到、一个待机 → 说不准",
      is_running("standby", "off", dry="unavailable") is None,
      is_running("standby", "off", dry="unavailable"))
check("双筒：两个都待机 → 没在洗",
      is_running("standby", "off", dry="standby") is False,
      is_running("standby", "off", dry="standby"))

# 没有「运行状态」sensor 的设备：只看启停
states[WASH_DRY_STOP].state = "off"
try:
    check("没有运行状态 sensor → 启停关就不算在洗",
          init._is_running(h_run, WASH_DRY) is False, init._is_running(h_run, WASH_DRY))
    states[WASH_DRY_STOP].state = "on"
    check("没有运行状态 sensor → 启停开就算在洗",
          init._is_running(h_run, WASH_DRY) is True, init._is_running(h_run, WASH_DRY))
finally:
    states[WASH_DRY_STOP].state = "off"
check("读不到启停 → 说不准", init._is_running(h_run, "switch.bu_cun_zai") is None,
      init._is_running(h_run, "switch.bu_cun_zai"))

print("\n== 配置保存：提交即落库 ==")


class FakeEntries:
    """只管 options 的 config_entries，记录每次写入。"""

    def __init__(self, entry):
        self.entry = entry
        self.writes = []

    def async_update_entry(self, entry, options=None, data=None):
        if options is not None:
            entry.options = options
            self.writes.append(options)
        if data is not None:
            entry.data = data


entry = Entry2({"entities": [VAC, AC], "speakers": [SPK], "verify_delay": 4.0,
                "confirm_entities": [], "enabled": True, "webhook_id": "wid"})
entry.options = {}
# 加一台米家设备，用来测「挑米家设备」也会即时落库
mi_ent = Entry("switch.mi_kettle", "电水壶", None, "d-mi")
mi_ent.platform = "xiaomi_home"
ents.append(mi_ent)
devs["d-mi"] = "电水壶"
h = Hass(states, ents, areas, devs)
h.config_entries = FakeEntries(entry)
flow = cf.EchoRosettaOptionsFlow()
flow.hass = h
flow.config_entry = entry

# 用户在「设备与音箱」里 X 掉空调、加上北卧音箱，点提交，**没有再点菜单里的「完成」**
asyncio.run(flow.async_step_edit({
    "entities": [VAC], "speakers": [SPK, SPK_NB], "verify_delay": 4.0,
    "confirm_entities": [], "enabled": True, "aliases": ""}))
check("X 掉的实体真的从配置里没了", entry.options.get("entities") == [VAC], entry.options)
check("新加的音箱真的进了配置", entry.options.get("speakers") == [SPK, SPK_NB], entry.options)
check("提交一次就写了盘", len(h.config_entries.writes) == 1, h.config_entries.writes)
check("webhook_id 没被塞进 options", "webhook_id" not in entry.options, entry.options)

# 再进一次「设备与音箱」：表单默认值应该反映刚保存的配置
form = asyncio.run(flow.async_step_edit())
defaults = {str(k): (k.default() if callable(k.default) else k.default)
            for k in form[1]["data_schema"].schema}
check("再进这一屏，看到的是刚改完的值",
      defaults.get("entities") == [VAC] and defaults.get("speakers") == [SPK, SPK_NB],
      defaults)

# 挑米家设备也即时落库（不用回去点保存）
mi = [e for e in cf._mi_hard_ids(h) if e]
if mi:
    asyncio.run(flow.async_step_mi_pick({"mi_pick": [mi[0]]}))
    check("挑完米家设备也即时保存", mi[0] in (entry.options.get("entities") or []),
          entry.options)
else:
    print("  - 桩里没有米家设备，跳过 mi_pick 落库用例")

print("\n== 执行回执：把整条链路记下来 ==")


async def run_trace(query, device, entry_data=None, delay=0):
    """跑一句，并带上回执对象 —— 界面上那条时间线就是它渲染出来的。"""
    h = Hass(states, ents, areas, devs)
    h.bus = Bus()
    h.services = Services()
    h.async_create_task = lambda coro: asyncio.ensure_future(coro)
    data = {"entities": CANDIDATES, "speakers": [SPK], "verify_delay": delay,
            "confirm_entities": [], "enabled": True}
    data.update(entry_data or {})
    entry = Entry2(data)
    payload = {"query": query, "device": {"name": device}, "rid": "t-1"}
    tr = init._new_trace(payload, None, entry)
    await init._handle(h, entry, payload, tr)
    if delay:
        # 回查里补「没响应」那句要等 0.2 秒，留够时间让它跑完
        await asyncio.sleep(delay + 0.4)
    return h, tr


h, tr = asyncio.run(run_trace("打开北卧空调", "客厅音箱"))
hush = tr.get("hush") or {}
act = tr.get("action") or {}
check("回执：记下了打断并补话", hush.get("ok") is True and bool(hush.get("text")), tr)
check("回执：记下了动的是哪台", "空调" in (act.get("name") or ""), tr)
check("回执：服务跟真的下发一致", act.get("service") == "climate.turn_on", tr)
check("回执：说「打开」不冒充成启动", act.get("verb") == "on", tr)
check("回执：标成「已执行」", tr.get("kind") == "done", tr)

# 没接管的原因要分类，不能一律「没听出说的是哪台设备」
h, tr = asyncio.run(run_trace("随便聊聊天气", "客厅音箱"))
check("回执：闲聊标成 chat", tr.get("why") == "chat", tr)
check("回执：没接管时不留动作", not tr.get("action"), tr)

h, tr = asyncio.run(run_trace("播放一首歌", "客厅音箱"))
check("回执：放歌标成 media", tr.get("why") == "media", tr)

h, tr = asyncio.run(run_trace("把客厅音箱的声音调小", "客厅音箱"))
check("回执：调音量也算 media", tr.get("why") == "media", tr)

# 播放类的说法远不止「播放」两个字。用户实测「暂停播放」被归成「没听出设备」，
# 因为词表里只有「停止播放 / 继续播放」，单独的「暂停 / 播放」压根没进表。
for q in ("暂停播放", "暂停", "继续播放", "停止播放", "下一首", "上一首",
          "下一集", "换首歌", "听广播", "音量小一点", "静音", "单曲循环",
          "把音乐关了", "放歌", "播新闻", "唱首歌"):
    h, tr = asyncio.run(run_trace(q, "客厅音箱"))
    check("回执：%s 算 media" % q, tr.get("why") == "media", tr)

# 但「暂停」也是家电动作：全屋认得出设备时按设备分类，别被播放词带走
check("分类：暂停扫地机 → 按设备归 not_included（不是播放类）",
      init._why_missed(hass, "暂停扫地机", {"entities": []}, None)[0] == "not_included",
      init._why_missed(hass, "暂停扫地机", {"entities": []}, None))
check("分类：暂停洗衣机 → 按设备归 not_included（不是播放类）",
      init._why_missed(hass, "暂停洗衣机", {"entities": []}, None)[0] == "not_included",
      init._why_missed(hass, "暂停洗衣机", {"entities": []}, None))

h, tr = asyncio.run(run_trace("打开电视", "客厅音箱"))
check("回执：设备在、但没进清单 → not_included", tr.get("why") == "not_included", tr)
check("回执：带上那台设备的名字", tr.get("why_name") == "电视", tr)

h, tr = asyncio.run(run_trace("打开加湿器", "客厅音箱"))
check("回执：有动作、家里没这台 → no_device", tr.get("why") == "no_device", tr)

# 同一台电视，如果它是米家平台 → 归到「米家设备」而不是「未纳入接管」
# 注意顺序：桩里的注册表是模块级的，建了新 Hass 就会把它换成新的 ——
# 非米家这条必须先测，否则查到的还是下面那个米家注册表。
check("分类：非米家在清单外 → not_included",
      init._why_missed(hass, "打开电视", {"entities": CANDIDATES}, None) == ("not_included", "电视"),
      init._why_missed(hass, "打开电视", {"entities": CANDIDATES}, None))

ents_mi = [Entry(e.entity_id, e.original_name, e.area_id, e.device_id,
                 "xiaomi_home" if e.entity_id == TV else e.platform) for e in ents]
h_mi = Hass(states, ents_mi, areas, devs)
h_mi.bus = Bus()
h_mi.services = Services()
h_mi.async_create_task = lambda coro: asyncio.ensure_future(coro)
check("分类：米家电视 → mi_device（带名字）",
      init._why_missed(h_mi, "打开电视", {"entities": CANDIDATES}, None) == ("mi_device", "电视"),
      init._why_missed(h_mi, "打开电视", {"entities": CANDIDATES}, None))
check("分类：没这台设备但有动作 → no_device",
      init._why_missed(hass, "打开加湿器", {"entities": CANDIDATES}, None) == ("no_device", ""))
check("分类：没动作也没设备 → chat",
      init._why_missed(hass, "今天多少度", {"entities": CANDIDATES}, None) == ("chat", ""))

# 米家设备交给小爱自己：这条最容易被误认成「没回传」
h, tr = asyncio.run(run_trace("打开空调", "客厅音箱", {"mi_entities": [AC]}))
check("回执：米家设备标成交给小爱", tr.get("why") == "mi_device", tr)

# 二次确认：问了但还没动，回执要能说清「在等你答复」
h, tr = asyncio.run(run_trace("启动洗干", "客厅音箱", {"confirm_entities": [WASH_DRY]}))
check("回执：待确认时标成 confirm", tr.get("kind") == "confirm", tr)
check("回执：问的那句带动作词", "确定要启动" in (tr.get("hush") or {}).get("text", ""), tr)
check("回执：待确认时没有动作", not tr.get("action"), tr)

# 机器没在洗 → 跳过一次确认。回执里得留个痕，日志才能写「没在洗、没再问」
h, tr = asyncio.run(run_trace("关闭洗干", "客厅音箱", {"confirm_entities": [WASH_DRY]}))
check("回执：没在洗时标了 idle_off", tr.get("idle_off") is True, tr)
check("回执：这种关闭算已执行", tr.get("kind") == "done", tr)
check("回执：没在洗也真发了关闭",
      (tr.get("action") or {}).get("service") == "switch.turn_off", tr)

# 回查：桩不模拟状态变化，所以结果应当是「没响应」—— 正是要显示给用户的那种
h, tr = asyncio.run(run_trace("打开北卧空调", "客厅音箱", delay=0.01))
check("回执：回查结果也回填了", isinstance(tr.get("verify"), dict), tr)
check("回执：状态没变判成没响应", (tr.get("verify") or {}).get("ok") is False, tr)

# 回执地址缓存：simulate 没有来源地址，不能把「空」记进缓存 ——
# 记了之后真 webhook 来了也不会再去试，回执从此断掉（这条踩过一次）
h_sim = Hass(states, ents, areas, devs)
h_sim.bus = Bus()
h_sim.services = Services()
h_sim.async_create_task = lambda coro: asyncio.ensure_future(coro)
entry_sim = Entry2({"entities": CANDIDATES})
tr_sim = init._new_trace({"query": "随便聊聊", "rid": "s-1"}, None, entry_sim)
asyncio.run(init._trace_post(h_sim, entry_sim, tr_sim))
info_sim = h_sim.data.get(init.DOMAIN, {}).get("e1", {})
check("没有来源地址时不缓存空地址", "trace_url" not in info_sim, info_sim)
tr_sim["_urls"] = ["http://127.0.0.1:1/api/trace"]
asyncio.run(init._trace_post(h_sim, entry_sim, tr_sim))
check("真有地址但都试不通时才记空", info_sim.get("trace_url") == "", info_sim)
check("试不通之后约好过一会儿再试", (info_sim.get("trace_retry_at") or 0) > 0, info_sim)

# 采集器自报地址（webhook 里的 `_collector`）：HA 不用再猜端口
class FakeReq:
    def __init__(self, remote):
        self.remote = remote


seeds = init._trace_seeds(FakeReq("172.19.0.2"), {"_collector": {"port": 8080, "urls": []}})
check("自报的端口优先用来源 IP 拼", seeds == ["http://172.19.0.2:8080/api/trace"], seeds)

seeds = init._trace_seeds(FakeReq("172.19.0.2"), {"_collector": {
    "port": 19991,
    "urls": ["http://192.168.11.142:19991/", "ftp://x", "u:p@1.2.3.4:80",
             "172.19.0.9:8080"]}})
check("自报的地址依次排上，坏的丢掉",
      seeds == ["http://172.19.0.2:19991/api/trace",
                "http://192.168.11.142:19991/api/trace",
                "http://172.19.0.9:8080/api/trace"], seeds)
check("同一个地址不重复试", len(seeds) == len(set(seeds)), seeds)

# 没有来源地址（比如反代 / 手动触发）时，自报的地址照样能用
seeds = init._trace_seeds(None, {"_collector": {"urls": ["http://10.0.0.5:19991"]}})
check("没有来源 IP 也能靠自报地址接上", seeds == ["http://10.0.0.5:19991/api/trace"], seeds)

# 老采集器不带 `_collector`：退回原来的两个端口
seeds = init._trace_seeds(FakeReq("192.168.11.142"), {"query": "开灯", "rid": "x"})
check("老采集器仍按两个标准端口试", seeds == ["http://192.168.11.142:19991/api/trace",
                                              "http://192.168.11.142:8080/api/trace"], seeds)
seeds = init._trace_seeds(FakeReq("8.8.8.8"), {"query": "开灯"})
check("公网来源不猜地址", seeds == [], seeds)
check("没有来源也没有自报 → 不试", init._trace_seeds(None, {}) == [], init._trace_seeds(None, {}))

# 新建链路时就该把自报地址带上，执行完才有地方回传
tr_new = init._new_trace({"query": "开灯", "rid": "n-1",
                          "_collector": {"port": 8080, "urls": []}}, FakeReq("172.19.0.2"), None)
check("新建回执就带上自报地址", tr_new.get("_urls") == ["http://172.19.0.2:8080/api/trace"],
      tr_new.get("_urls"))

# 缓存失效（采集器换了 IP / 重装容器）时不该一直错下去：同一轮里试自报地址
info_sim["trace_url"] = "http://127.0.0.1:1/api/trace"
info_sim.pop("trace_retry_at", None)
tr_sim["_urls"] = ["http://127.0.0.1:2/api/trace"]
asyncio.run(init._trace_post(h_sim, entry_sim, tr_sim))
check("缓存地址坏了也不会卡死在它上面", info_sim.get("trace_url") in ("", "http://127.0.0.1:2/api/trace"),
      info_sim)

# 全部不通的那 5 分钟里不再重复试（否则每条指令白等两个超时）
info_sim["trace_url"] = ""
info_sim["trace_retry_at"] = 9999999999
tr_sim["_urls"] = ["http://127.0.0.1:3/api/trace"]
asyncio.run(init._trace_post(h_sim, entry_sim, tr_sim))
check("冷却期内不重复尝试", info_sim.get("trace_retry_at") == 9999999999, info_sim)
info_sim["trace_retry_at"] = 0
asyncio.run(init._trace_post(h_sim, entry_sim, tr_sim))
check("冷却期过会重新试", (info_sim.get("trace_retry_at") or 0) > 1e9, info_sim)

print("\n%d 项通过，%d 项失败" % (len(ok), len(bad)))
if bad:
    print("失败：", bad)
    sys.exit(1)
