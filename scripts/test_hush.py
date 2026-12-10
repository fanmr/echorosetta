"""压住小爱（闪避档）的回归测试：不装 HA，纯标准库 + 桩。

两件事必须一直对：
  · 音量一定要还回去 —— 压到 0 之后崩了/重启了，下次启动要能把音箱救回来，
    否则用户看到的就是「装了这个集成，音箱哑了」；
  · 档位要按台生效 —— 北卧那台 L05C 的 pause 是空转，客厅 L17A 反而正常，
    一台台选才是这个功能的重点。

跑法：python scripts/test_hush.py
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
    """压音量状态的落盘桩：挂在 hass 上，换 hass 不会串。"""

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
init = importlib.import_module("cc.__init__")

SPK = "media_player.xiaomi_cn_1177303034_l17a"
SPK_NB = "media_player.xiaomi_cn_586301960_l05c"
NOTIFY = "notify.xiaomi_cn_586301960_l05c_play_text_a_5_3"


class State:
    def __init__(self, eid, friendly, vol=0.3):
        self.entity_id = eid
        self.state = "on"
        self.attributes = {"friendly_name": friendly}
        if vol is not None:
            self.attributes["volume_level"] = vol


class Svc:
    def __init__(self, states=None):
        self.calls = []
        self.states = states if states is not None else {}

    async def async_call(self, domain, service, data, blocking=True):
        self.calls.append((domain + "." + service, dict(data)))
        # volume_set 要真的改掉状态：真实设备是云端往返，这里立即生效。
        # 不这么做 `_await_quiet` 会等到超时（测的是逻辑，不是云端延迟）。
        if domain == "media_player" and service == "volume_set":
            eids = data.get("entity_id")
            eids = [eids] if isinstance(eids, str) else (eids or [])
            for eid in eids:
                st = self.states.get(eid)
                if st is not None:
                    st.attributes["volume_level"] = float(data.get("volume_level") or 0)
        return None


class Loop:
    def __init__(self):
        self.cbs = []

    def call_later(self, delay, fn):
        self.cbs.append((delay, fn))

    def fire(self):
        for _, fn in self.cbs:
            fn()
        self.cbs = []


class Hass:
    def __init__(self, states, loop=None):
        self.states = types.SimpleNamespace(get=lambda e: states.get(e))
        self.services = Svc(states)
        self.data = {}
        self.loop = loop
        self._store_data = {}
        self.tasks = []

    def async_create_task(self, coro):
        self.tasks.append(coro)


def new_hass(vol=0.3, loop=None):
    states = {SPK: State(SPK, "客厅音箱 音箱", vol),
              SPK_NB: State(SPK_NB, "北卧音箱 音箱", vol)}
    return Hass(states, loop)


ok, bad = [], []


def check(label, cond, detail=""):
    (ok if cond else bad).append(label)
    print(("  ✓ " if cond else "  ✗ ") + label + ("" if cond else "  <<< " + str(detail)))


print("档位解析")
check("中文「闪避」", const.norm_hush("闪避") == const.HUSH_DUCK)
check("英文 duck", const.norm_hush("DUCK") == const.HUSH_DUCK)
check("中文「温和」", const.norm_hush("温和") == const.HUSH_PAUSE)
check("认不出来用默认档", const.norm_hush("随便写") == const.DEFAULT_HUSH)
check("空值也是默认档", const.norm_hush(None) == const.DEFAULT_HUSH)

parsed = const.parse_hush(
    "北卧音箱 = 闪避\n"
    "客厅音箱：温和\n"
    "# 注释行\n"
    "乱写一行没有等号\n"
    "media_player.x = duck\n"
    "只写名字 =\n")
check("按行解析，坏行忽略", parsed == {"北卧音箱": "duck", "客厅音箱": "pause",
                                       "media_player.x": "duck"}, parsed)
check("回显能再解析回来", const.parse_hush(const.hush_text(parsed)) == parsed,
      const.hush_text(parsed))

print("\n按台选档")
h = new_hass()
info = {"_opts": {}, "_dev_name": "北卧音箱"}
check("没配过 → 默认闪避", init._hush_mode(h, SPK_NB, info) == const.HUSH_DUCK)
check("默认档可改成温和",
      init._hush_mode(h, SPK, {"_opts": {const.CONF_HUSH_DEFAULT: "温和"}}) == const.HUSH_PAUSE)
check("按音箱名单独设",
      init._hush_mode(h, SPK_NB, {"_opts": {const.CONF_HUSH: {"北卧音箱": "温和"}},
                                  "_dev_name": "北卧音箱"}) == const.HUSH_PAUSE)
check("按实体 ID 单独设",
      init._hush_mode(h, SPK, {"_opts": {const.CONF_HUSH: {SPK: "温和"}}}) == const.HUSH_PAUSE)
check("HA 里名字多一截也认（北卧音箱 → 北卧音箱 音箱）",
      init._hush_mode(h, SPK_NB, {"_opts": {const.CONF_HUSH: {"北卧音箱": "温和"}}})
      == const.HUSH_PAUSE)
check("没被单独指定的那台还用默认",
      init._hush_mode(h, SPK, {"_opts": {const.CONF_HUSH: {"北卧音箱": "温和"}}})
      == const.HUSH_DUCK)

print("\n闪避：压音量与还原")


async def t_duck():
    h = new_hass(0.3)
    got = await init._duck(h, SPK_NB)
    check("压住了", got is True)
    check("把音量发到 0", h.services.calls == [("media_player.volume_set",
                                                {"entity_id": SPK_NB, "volume_level": 0})],
          h.services.calls)
    check("原音量落盘了", h._store_data.get(init.DUCK_STORE_KEY) == {SPK_NB: 0.3},
          h._store_data)
    h.services.calls.clear()
    await init._unduck(h, SPK_NB)
    check("还原成原音量", h.services.calls == [("media_player.volume_set",
                                               {"entity_id": SPK_NB, "volume_level": 0.3})],
          h.services.calls)
    check("还原后清空落盘", h._store_data.get(init.DUCK_STORE_KEY) == {}, h._store_data)
    await init._unduck(h, SPK_NB)
    check("重复还原是空操作", h.services.calls == [("media_player.volume_set",
                                                   {"entity_id": SPK_NB,
                                                    "volume_level": 0.3})], h.services.calls)

    h2 = new_hass(None)
    check("没有音量属性 → 不压，退回只暂停", await init._duck(h2, SPK) is False)
    check("没压过就不该发命令", h2.services.calls == [], h2.services.calls)

    h3 = new_hass(0.0)
    check("本来就是 0 → 不当成压过", await init._duck(h3, SPK) is False)
    check("不会把 0 记成原音量", h3._store_data.get(init.DUCK_STORE_KEY) is None, h3._store_data)

    # 上一轮的压还没还、新一轮又来：必须仍算压住。以前这里直接返回 False，
    # 调用方就当「没压住」跳过遮罩直接开口，而上轮的定时器一到点就把音量还了
    # —— 这一轮等于完全没遮。
    h4 = new_hass(0.3)
    await init._duck(h4, SPK)
    check("第一轮压住并记住 0.3", init._ducked.get(SPK) == 0.3, init._ducked)
    check("音量已经是 0 → 仍算压住", await init._duck(h4, SPK) is True)
    check("原值不被覆盖成 0", init._ducked.get(SPK) == 0.3, init._ducked)
    await init._unduck(h4, SPK)
    check("还回去仍是 0.3",
          h4.services.calls[-1] == ("media_player.volume_set",
                                    {"entity_id": SPK, "volume_level": 0.3}),
          h4.services.calls)


asyncio.run(t_duck())

print("\n等音量真的静下来再计时")


async def t_quiet():
    h = new_hass(0.3)     # 状态一直是 0.3：模拟云端还没执行
    t0 = time.time()
    got = await init._await_quiet(h, SPK, timeout=0.3)
    check("等不到就返回 False，不无限等",
          got is False and time.time() - t0 < 1.0, (got, time.time() - t0))
    h2 = new_hass(0.0)
    check("本来已经静音 → 立刻 True", await init._await_quiet(h2, SPK) is True)
    h3 = new_hass(None)
    check("拿不到音量属性 → 不等、返回 False",
          await init._await_quiet(h3, SPK) is False)


asyncio.run(t_quiet())

print("\n重启兜底：音量还压在 0")


async def t_restore():
    h = new_hass(0.0)
    h._store_data[init.DUCK_STORE_KEY] = {SPK_NB: 0.3}
    n = await init._duck_restore_leftovers(h)
    check("救回一台", n == 1)
    check("发的是还原命令", h.services.calls == [("media_player.volume_set",
                                                 {"entity_id": SPK_NB, "volume_level": 0.3})],
          h.services.calls)
    check("救完清空", h._store_data.get(init.DUCK_STORE_KEY) == {}, h._store_data)

    h2 = new_hass(0.5)
    h2._store_data[init.DUCK_STORE_KEY] = {SPK_NB: 0.3}
    check("用户自己调过音量就不动", await init._duck_restore_leftovers(h2) == 0)
    check("也没发命令", h2.services.calls == [], h2.services.calls)


asyncio.run(t_restore())

print("\n闪避：压够再还（遮罩窗口）")


async def t_mask():
    """有补话时也要压住一小会儿。

    这条是被实测打回来才补的：一开始写完是「压 → 立刻还 → 补话」，
    HA 历史里音量只在 0 上停了 60 毫秒，北卧那台照样把小半句漏出来。
    """
    check("默认遮罩窗口在 0.5~2 秒之间", 0.5 <= init.DUCK_MASK <= 2.0, init.DUCK_MASK)

    keep = init.DUCK_MASK
    init.DUCK_MASK = 0.05
    h = new_hass(0.3)
    t0 = time.time()
    await init._hush_and_say(h, SPK_NB, NOTIFY, "好的，开了", {"_opts": {}})
    dt = time.time() - t0
    init.DUCK_MASK = keep

    names = [c[0] for c in h.services.calls]
    check("顺序没变：压 → 暂停 → 还 → 补话",
          names == ["media_player.volume_set", "media_player.media_pause",
                    "media_player.volume_set", "notify.send_message"], names)
    check("压和还之间确实等了遮罩窗口", dt >= 0.045, round(dt, 3))


asyncio.run(t_mask())

print("\n整条：闪避 + 补话")


async def t_say():
    init.DUCK_MASK = 0        # 这条只验顺序和回执，不用真等
    h = new_hass(0.3)
    tr = {}
    info = {"_tr": tr, "_opts": {}, "_dev_name": "北卧音箱"}
    await init._hush_and_say(h, SPK_NB, NOTIFY, "好的，开了", info)
    names = [c[0] for c in h.services.calls]
    check("顺序是：压音量 → 暂停 → 还原 → 补话",
          names == ["media_player.volume_set", "media_player.media_pause",
                    "media_player.volume_set", "notify.send_message"], names)
    check("先压到 0，再还原成 0.3",
          h.services.calls[0][1]["volume_level"] == 0
          and h.services.calls[2][1]["volume_level"] == 0.3, h.services.calls)
    check("回执记了档位和「压住了」",
          tr["hush"]["mode"] == "duck" and tr["hush"]["duck"] is True, tr.get("hush"))
    check("回执记了补的话", tr["hush"]["text"] == "好的，开了", tr.get("hush"))

    # 温和档：只暂停，不碰音量
    h2 = new_hass(0.3)
    tr2 = {}
    info2 = {"_tr": tr2, "_opts": {const.CONF_HUSH_DEFAULT: "温和"}}
    await init._hush_and_say(h2, SPK, NOTIFY, "好的，开了", info2)
    names2 = [c[0] for c in h2.services.calls]
    check("温和档只暂停 + 补话",
          names2 == ["media_player.media_pause", "notify.send_message"], names2)
    check("温和档回执写 pause", tr2["hush"]["mode"] == "pause", tr2.get("hush"))

    # 只停嘴（不补话）：先压住，过一会儿再还回去
    loop = Loop()
    h3 = new_hass(0.3, loop=loop)
    await init._hush_and_say(h3, SPK_NB, None, "", {"_opts": {}})
    check("只停嘴时不立刻还原",
          [c[1].get("volume_level") for c in h3.services.calls if c[0].endswith("volume_set")]
          == [0], h3.services.calls)
    check("排了一次延迟还原", len(loop.cbs) == 1 and loop.cbs[0][0] == init.DUCK_HOLD, loop.cbs)
    loop.fire()
    check("到点后排了还原任务", len(h3.tasks) == 1, h3.tasks)
    for coro in h3.tasks:
        await coro
    check("还原命令发了 0.3",
          [c[1].get("volume_level") for c in h3.services.calls if c[0].endswith("volume_set")]
          == [0, 0.3], h3.services.calls)

    # 没有音量控制的老固件：退回只暂停，回执要写清楚
    h4 = new_hass(None)
    tr4 = {}
    await init._hush_and_say(h4, SPK, NOTIFY, "好的，开了",
                             {"_tr": tr4, "_opts": {}})
    check("没有音量属性 → 仍能补话",
          [c[0] for c in h4.services.calls] == ["media_player.media_pause",
                                                "notify.send_message"], h4.services.calls)
    check("回执说没压住（duck=False）", tr4["hush"]["duck"] is False, tr4.get("hush"))


asyncio.run(t_say())

# ---------- 压多久：按小爱这句回复还剩多少字算 ----------
# 固定 0.6 秒只盖得住开头两三个字，而「没有发现可以操作的洗衣机，先去米家
# 绑定设备吧」有 20 个字、要说 4 秒多 —— 用户听到的就是「小爱说全了」。
_now = time.time()


def mask_of(answer, ago=0.0, heard=True):
    return init._mask_len({"_answer": answer,
                           "_heard_at": (_now - ago) if heard else 0})


_LONG = "没有发现可以操作的洗衣机，先去米家绑定设备吧"      # 22 字，约 4.8 秒

check("短回复（「好的」两个字）只压最小那档",
      init.DUCK_MASK <= mask_of("好的", 1.0) <= 0.8, mask_of("好的", 1.0))
check("长回复按字数算，但封顶 DUCK_MASK_MAX",
      mask_of(_LONG) == init.DUCK_MASK_MAX, mask_of(_LONG))
# 12-10 实测：19:13:37 的记录、19:13:44 才动手（差 7 秒），用户只漏了开头两个字
# —— 说明小爱的播报并不跟着采集延迟走。以前按「已过去 7 秒」扣减，直接回落到
# 0.6 秒，整句全听见。
check("晚到 3 秒照样压满（播放不跟采集延迟走）",
      mask_of(_LONG, 3.0) == init.DUCK_MASK_MAX, mask_of(_LONG, 3.0))
check("晚到 7 秒（就是那次实测）也照样压满",
      mask_of(_LONG, 7.0) == init.DUCK_MASK_MAX, mask_of(_LONG, 7.0))
check("实在到得太晚（>12 秒）就不压了：它早念完了，压住只是白等",
      mask_of(_LONG, 15.0) == init.DUCK_MASK, mask_of(_LONG, 15.0))
check("超长回复不无限压：封顶 DUCK_MASK_MAX",
      mask_of("啊" * 60) == init.DUCK_MASK_MAX, mask_of("啊" * 60))
check("没有回复文本 → 最小遮罩", mask_of("") == init.DUCK_MASK, mask_of(""))
check("老采集器不带 t → 仍按字数压（宁可多压，别漏）",
      mask_of("啊" * 20, heard=False) == init.DUCK_MASK_MAX,
      mask_of("啊" * 20, heard=False))
check("两句之间留够间隔（0.8 秒实测被听成一句）", init.ACK_GAP >= 1.2, init.ACK_GAP)
check("封顶不超过 3 秒：压太久会错过「我们插话打断它」的窗口",
      init.DUCK_MASK_MAX <= 3.0, init.DUCK_MASK_MAX)

print("\n%d 项通过，%d 项失败" % (len(ok), len(bad)))
if bad:
    print("失败：", bad)
    sys.exit(1)
