"""回查与「先做后说」的回归测试：不装 HA，纯标准库 + 桩。

以前是「先说好的，再去查」，查出来没成又说一句「没响应」—— 自己打自己脸。
现在是「先下发，回查完再说」：成了说「好的，开了」，没成说「XX没动」。

三件事必须一直对：
  · 判定看「应该变成什么」，不是「变没变」—— 空调本来就开着，说「打开空调」
    状态不会变，按「变了没有」判会冤枉设备；
  · 判不了的（button/script、L05C 那种状态永远 on 的 media_player）不判失败；
  · 压住小爱的音量要一直保持到开口那一刻，中间不能漏。

跑法：python scripts/test_verify.py
"""

import asyncio
import pathlib
import sys
import time
import types

# ---------- 桩：homeassistant ----------


def mod(name, **attrs):
    m = types.ModuleType(name)
    for k, v in attrs.items():
        setattr(m, k, v)
    sys.modules[name] = m
    return m


class _Base:
    pass


mod("homeassistant")
mod("homeassistant.core", HomeAssistant=_Base, ServiceCall=_Base, callback=lambda f: f)
mod("homeassistant.config_entries", ConfigEntry=_Base, ConfigFlow=_Base, OptionsFlow=_Base)
mod("homeassistant.components")
mod("homeassistant.components.webhook",
    async_register=lambda *a, **k: None,
    async_unregister=lambda *a, **k: None,
    async_generate_id=lambda: "wh")
helpers = mod("homeassistant.helpers")
mod("homeassistant.helpers.config_validation", string=str)
mod("homeassistant.helpers.network", get_url=lambda *a, **k: "")
mod("aiohttp", ClientTimeout=lambda *a, **k: None)
mod("homeassistant.helpers.aiohttp_client", async_get_clientsession=lambda hass: None)


class _Store:
    def __init__(self, hass, version, key):
        self.hass, self.key = hass, key

    def _bag(self):
        bag = getattr(self.hass, "_store_data", None)
        if bag is None:
            bag = {}
            self.hass._store_data = bag
        return bag

    async def async_load(self):
        return self._bag().get(self.key)

    async def async_save(self, data):
        self._bag()[self.key] = data


mod("homeassistant.helpers.storage", Store=_Store)

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "custom_components"))
import importlib  # noqa: E402

pkg = types.ModuleType("cc")
pkg.__path__ = [str(ROOT / "custom_components" / "echorosetta")]
sys.modules["cc"] = pkg
const = importlib.import_module("cc.const")
control = importlib.import_module("cc.control")
init = importlib.import_module("cc.__init__")

SPK = "media_player.xiaomi_cn_1177303034_l17a"
NOTIFY = "notify.xiaomi_cn_1177303034_l17a_play_text_a_7_3"
STRIP = "switch.bei_wo_deng_dai"
AC = "climate.bei_wo_bei_wo_kong_diao"
VAC = "vacuum.sao_di_ji"
LIGHT = "light.ke_ting_deng"
LOCK = "lock.men_suo"
COVER = "cover.chuang_lian"

ok, bad = [], []


def check(label, cond, detail=""):
    (ok if cond else bad).append(label)
    print(("  ✓ " if cond else "  ✗ ") + label + ("" if cond else "  <<< " + str(detail)))


class State:
    def __init__(self, eid, name, state="off", **attrs):
        self.entity_id = eid
        self.state = state
        self.attributes = {"friendly_name": name, **attrs}


class Bus:
    def __init__(self):
        self.events = []

    def async_fire(self, name, data=None):
        self.events.append((name, data or {}))


class Svc:
    def __init__(self, respond=None):
        self.calls = []
        self.respond = respond

    async def async_call(self, domain, service, data, blocking=True):
        self.calls.append((domain + "." + service, dict(data)))
        if self.respond:
            await self.respond(domain + "." + service, data)
        return None


class Loop:
    """HA 的 loop.call_later 桩：只记下来、不真跑（真跑的是兜底还原，不该抢在前面）。"""

    def __init__(self):
        self.cbs = []

    def call_later(self, delay, fn):
        self.cbs.append((delay, fn))


class Hass:
    def __init__(self, states, respond=None):
        self._states = states
        self.states = types.SimpleNamespace(get=lambda e: states.get(e))
        self.services = Svc(respond)
        self.bus = Bus()
        self.data = {}
        self._store_data = {}
        self.tasks = []
        self.loop = Loop()

    def async_create_task(self, coro):
        fut = asyncio.ensure_future(coro)
        self.tasks.append(fut)
        return fut

    async def drain(self):
        """等后台那条「回查 + 补话」跑完。"""
        while self.tasks:
            batch, self.tasks = self.tasks, []
            await asyncio.gather(*batch)


def new_hass(respond=None, **over):
    st = {
        STRIP: State(STRIP, "北卧灯带"),
        AC: State(AC, "空调", "off", min_temp=16, max_temp=30,
                  temperature=26, hvac_mode="off"),
        VAC: State(VAC, "扫地机", "docked", battery_level=80),
        LIGHT: State(LIGHT, "客厅灯", "off", supported_color_modes=["brightness"],
                     brightness=0),
        LOCK: State(LOCK, "门锁", "unlocked"),
        COVER: State(COVER, "窗帘", "closed"),
        SPK: State(SPK, "客厅音箱 音箱", "on", volume_level=0.3),
    }
    st.update(over)
    return Hass(st, respond)


def said(h):
    return [c[1]["message"] for c in h.services.calls if c[0] == "notify.send_message"]


def names(h):
    return [c[0] for c in h.services.calls]


# ---------- 1. 判定：应该变成什么 ----------

print("判定：按期望状态，不按「变了没有」")

st_off = State(STRIP, "灯带")
e = control.expect("switch", "switch.turn_on", {}, st_off)
check("开关打开 → 期望 on", control.matches(State(STRIP, "灯带", "on"), e), e)
check("还是 off → 不算成", not control.matches(State(STRIP, "灯带", "off"), e), e)

e = control.expect("switch", "switch.turn_off", {}, State(STRIP, "灯带", "on"))
check("关闭 → 期望 off", control.matches(State(STRIP, "灯带", "off"), e), e)

e = control.expect("light", "light.turn_on", {"brightness_pct": 60},
                   State(LIGHT, "灯", "off", brightness=0))
check("调亮度 → 还要验亮度",
      len(e) == 2 and e[1]["attr"] == "brightness", e)
check("亮度 60% ≈ 153", abs(e[1]["value"] - 153) <= 1, e[1])
check("亮度真到 150 → 算成", control.matches(State(LIGHT, "灯", "on", brightness=150), e))
check("只亮了但亮度没跟上 → 不算成",
      not control.matches(State(LIGHT, "灯", "on", brightness=40), e))

e = control.expect("light", "light.turn_on", {"brightness_step_pct": 20},
                   State(LIGHT, "灯", "on", brightness=100))
check("亮一点 → 只要亮度变了",
      control.matches(State(LIGHT, "灯", "on", brightness=140), e)
      and not control.matches(State(LIGHT, "灯", "on", brightness=100), e), e)

e = control.expect("climate", "climate.set_temperature", {"temperature": 24},
                   State(AC, "空调", "cool", temperature=26))
check("设温度 → 期望 24 度（容差 0.6）",
      control.matches(State(AC, "空调", "cool", temperature=24.4), e)
      and not control.matches(State(AC, "空调", "cool", temperature=26), e), e)

# 这条是关键：空调本来就开着，说「打开空调」状态不会变
e = control.expect("climate", "climate.turn_on", {}, State(AC, "空调", "cool"))
check("空调本来开着 → 打开也算成（老逻辑会冤枉它）",
      control.matches(State(AC, "空调", "cool"), e), e)
check("空调真的关了 → 才算没成", not control.matches(State(AC, "空调", "off"), e), e)

e = control.expect("lock", "lock.lock", {}, State(LOCK, "门锁", "unlocked"))
check("上锁 → 期望 locked", control.matches(State(LOCK, "门锁", "locked"), e), e)

e = control.expect("cover", "cover.open_cover", {}, State(COVER, "窗帘", "closed"))
check("开窗帘：正在开也算成（电机要跑一会儿）",
      control.matches(State(COVER, "窗帘", "opening"), e)
      and control.matches(State(COVER, "窗帘", "open"), e), e)

check("media_player 判不了（L05C 状态永远 on）",
      control.expect("media_player", "media_player.media_pause", {},
                     State(SPK, "音箱", "on")) is None)
check("vacuum 判不了", control.expect("vacuum", "vacuum.start", {}, None) is None)
check("button 判不了", control.expect("button", "button.press", {}, None) is None)


# ---------- 2. 轮询：快就早说，慢就等满 ----------

print("\n轮询回查")


async def t_wait():
    st = {"switch.x": State("switch.x", "灯", "off")}

    async def flip():
        await asyncio.sleep(0.25)
        st["switch.x"].state = "on"

    h = new_hass(**st)
    asyncio.ensure_future(flip())
    t0 = time.time()
    got = await init._wait_result(h, "switch.x", "switch.turn_on", {}, 3.0)
    dt = time.time() - t0
    check("设备 0.25 秒后才变 → 等到了", got[0] is True, got)
    check("一命中就返回，不死等满 3 秒", dt < 1.2, round(dt, 2))
    check("回执里有耗时", isinstance(got[2], int), got)

    h = new_hass()
    got = await init._wait_result(h, STRIP, "switch.turn_on", {}, 0.6)
    check("一直不变 → 判没成", got[0] is False and got[1] == "timeout", got)
    check("等满了上限才下结论", got[2] >= 500, got)

    h = new_hass()
    got = await init._wait_result(h, VAC, "vacuum.start", {}, 0.6)
    check("判不了的设备 → ok=None，不当成失败", got == (None, "no_state", 0), got)


asyncio.run(t_wait())


# ---------- 3. 先做后说：整条链路 ----------

print("\n先做后说：下发 → 回查 → 才开口")


async def t_flow():
    init.DUCK_MASK = 0.05      # 只验顺序，不必真等
    init.ACK_GAP = 0.02
    async def turn_on(service, data):
        if service == "switch.turn_on":
            data and None
            h._states[STRIP].state = "on"

    h = new_hass(respond=turn_on)
    opts = {"entities": [STRIP], "verify_delay": 1.0, "confirm_entities": [],
            "enabled": True}
    info = {"_opts": opts, "_dev_name": "客厅音箱"}
    await init._execute(h, opts, info, entity_id=STRIP, verb="on", value=None,
                        query="打开北卧灯带", speaker=SPK, notify=NOTIFY,
                        device={"name": "客厅音箱"})
    check("webhook 不等回查（任务扔后台）", len(h.tasks) == 1, h.tasks)
    check("先应一声「好的」，不等结果", said(h) == ["好的"], h.services.calls)
    await h.drain()

    order = names(h)
    check("顺序：压音量 → 暂停 → 还原 + 应声 → 下发 → 说结果",
          order == ["media_player.volume_set", "media_player.media_pause",
                    "media_player.volume_set", "notify.send_message",
                    "switch.turn_on", "notify.send_message"], order)
    check("说「好的」+「开了」", said(h) == ["好的", "开了"], said(h))
    check("压到 0 又还原成 0.3",
          [c[1].get("volume_level") for c in h.services.calls
           if c[0] == "media_player.volume_set"] == [0, 0.3], h.services.calls)

    # 本来就开着：老逻辑按「变了没有」会报没响应
    async def nothing(service, data):
        return None

    h2 = new_hass(respond=nothing, **{AC: State(AC, "空调", "cool", min_temp=16,
                                                max_temp=30, temperature=26,
                                                hvac_mode="cool")})
    opts2 = dict(opts, entities=[AC])
    await init._execute(h2, opts2, {"_opts": opts2}, entity_id=AC, verb="on",
                        value=None, query="打开空调", speaker=SPK, notify=NOTIFY)
    await h2.drain()
    check("空调本来就开着 → 仍说「好的」+「开了」", said(h2) == ["好的", "开了"], said(h2))

    # 没成：等满上限后说「没动」
    h3 = new_hass(respond=nothing)
    opts3 = dict(opts, verify_delay=0.6)
    await init._execute(h3, opts3, {"_opts": opts3}, entity_id=STRIP, verb="on",
                        value=None, query="打开北卧灯带", speaker=SPK, notify=NOTIFY)
    await h3.drain()
    check("没成 → 说「好的」+「北卧灯带没动」",
          said(h3) == ["好的", "北卧灯带没动"], said(h3))
    check("没成也要把音量还回去",
          [c[1].get("volume_level") for c in h3.services.calls
           if c[0] == "media_player.volume_set"] == [0, 0.3], h3.services.calls)

    # 判不了的设备：说成功，别冤枉
    h4 = new_hass(respond=nothing)
    opts4 = dict(opts, entities=[VAC])
    await init._execute(h4, opts4, {"_opts": opts4}, entity_id=VAC, verb="on",
                        value=None, query="启动扫地机", speaker=SPK, notify=NOTIFY)
    await h4.drain()
    check("判不了 → 按已下发说「好的」+「开了」", said(h4) == ["好的", "开了"], said(h4))

    # 服务调用当场报错：立刻说「没响应」，不用等回查
    async def boom(service, data):
        if service == "switch.turn_on":
            raise RuntimeError("设备离线")

    h5 = new_hass(respond=boom)
    opts5 = dict(opts, verify_delay=2.0)
    await init._execute(h5, opts5, {"_opts": opts5}, entity_id=STRIP, verb="on",
                        value=None, query="打开北卧灯带", speaker=SPK, notify=NOTIFY)
    check("调用报错 → 应过声后立刻说「没响应」（不等 2 秒）",
          said(h5) == ["好的", "北卧灯带没响应"], said(h5))
    check("报错时不留后台任务", not h5.tasks, h5.tasks)

    # 回查秒回也别急着还音量：小爱那句可能还在说
    keep = init.DUCK_MASK
    init.DUCK_MASK = 0.4
    h6 = new_hass(respond=turn_on)
    opts6 = dict(opts, verify_delay=2.0)
    t0 = time.time()
    await init._execute(h6, opts6, {"_opts": opts6}, entity_id=STRIP, verb="on",
                        value=None, query="打开北卧灯带", speaker=SPK, notify=NOTIFY)
    await h6.drain()
    dt = time.time() - t0
    init.DUCK_MASK = keep
    check("设备秒回 → 也要压够遮罩窗口才应声", dt >= 0.35, round(dt, 2))

    # 设备秒回时回查 0 毫秒就命中，两句会挤在一起 —— 「好的」被「开了」截断。
    # ACK_GAP 保证第一句说完，第二句才接上。
    keep_gap = init.ACK_GAP
    init.ACK_GAP = 0.3
    h7 = new_hass()
    h7._states[STRIP].state = "off"

    async def turn_on7(service, data):
        if service == "switch.turn_on":
            h7._states[STRIP].state = "on"

    h7.services.respond = turn_on7
    opts7 = dict(opts, verify_delay=2.0)
    t0 = time.time()
    await init._execute(h7, opts7, {"_opts": opts7}, entity_id=STRIP, verb="on",
                        value=None, query="打开北卧灯带", speaker=SPK, notify=NOTIFY)
    await h7.drain()
    dt = time.time() - t0
    init.ACK_GAP = keep_gap
    check("两句之间留足间隔（「好的」不被截断）", dt >= 0.3, round(dt, 2))
    check("间隔之后仍说完整两句", said(h7) == ["好的", "开了"], said(h7))


asyncio.run(t_flow())


# ---------- 4. 回执 ----------

print("\n回执")


async def t_trace():
    init.DUCK_MASK = 0.05
    init.ACK_GAP = 0.02
    async def turn_on(service, data):
        if service == "switch.turn_on":
            h._states[STRIP].state = "on"

    h = new_hass(respond=turn_on)
    opts = {"entities": [STRIP], "verify_delay": 1.0, "confirm_entities": []}
    tr = init._new_trace({"rid": "t1", "query": "打开北卧灯带",
                          "device": {"name": "客厅音箱"}})
    info = {"_opts": opts, "_dev_name": "客厅音箱", "_tr": tr}
    await init._execute(h, opts, info, entity_id=STRIP, verb="on", value=None,
                        query="打开北卧灯带", speaker=SPK, notify=NOTIFY)
    await h.drain()
    check("回执记了「成了」", (tr.get("verify") or {}).get("ok") is True, tr.get("verify"))
    check("回执记了耗时", isinstance((tr.get("verify") or {}).get("ms"), int), tr.get("verify"))
    check("回执记了两句（应声 + 结果）",
          (tr.get("hush") or {}).get("text") == "好的 · 开了", tr.get("hush"))

    h2 = new_hass(respond=lambda s, d: asyncio.sleep(0))
    opts2 = dict(opts, verify_delay=0.5)
    tr2 = init._new_trace({"rid": "t2", "query": "打开北卧灯带"})
    await init._execute(h2, opts2, {"_opts": opts2, "_tr": tr2}, entity_id=STRIP,
                        verb="on", value=None, query="打开北卧灯带",
                        speaker=SPK, notify=NOTIFY)
    await h2.drain()
    check("没成时回执写 why=timeout",
          (tr2.get("verify") or {}).get("why") == "timeout", tr2.get("verify"))

    h3 = new_hass(respond=lambda s, d: asyncio.sleep(0))
    opts3 = dict(opts, entities=[VAC])
    tr3 = init._new_trace({"rid": "t3", "query": "启动扫地机"})
    await init._execute(h3, opts3, {"_opts": opts3, "_tr": tr3}, entity_id=VAC,
                        verb="on", value=None, query="启动扫地机",
                        speaker=SPK, notify=NOTIFY)
    await h3.drain()
    check("判不了时回执 ok=None / why=no_state",
          (tr3.get("verify") or {}) == {"ok": None, "ms": 0, "why": "no_state"},
          tr3.get("verify"))


asyncio.run(t_trace())

print("\n%d 项通过，%d 项失败" % (len(ok), len(bad)))
if bad:
    print("失败：" + str(bad))
    sys.exit(1)
