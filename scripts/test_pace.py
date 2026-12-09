"""采集节奏的回归测试：不装 HA，纯标准库。

两件事要一直成立：
  · 刚说过话的那台按设定节奏拉（默认 1 秒），别被别的音箱拖着走；
  · 安静下来的那台自动放慢，一听到话立刻回到正常节奏。

放慢不是省事，是保命：每台每次都是一次小米云端请求，间隔越短越容易被限流；
而半夜没人说话时 1 秒一次纯属浪费。改排期前先跑一遍。

跑法：python scripts/test_pace.py
"""

import os
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix="echorosetta-pace-")
os.environ["DATA_DIR"] = TMP          # 必须在 import app.* 之前
sys.path.insert(0, ROOT)

from app import poller as poller_mod  # noqa: E402
from app import xiaomi  # noqa: E402

ok, bad = [], []


def check(name, cond, detail=""):
    (ok if cond else bad).append(name)
    print(("  ok  " if cond else "  FAIL") + "  " + name + ("" if cond else "   → %s" % (detail,)))


class Cfg:
    user_id, pass_token, client_id = "u", "p", "c"

    def __init__(self, interval=1.0, devices=None):
        self._iv = interval
        self.devices = devices or []
        self.saved = []

    def get(self, *a, **kw):
        if a[:2] == ("poller", "interval"):
            return self._iv
        return kw.get("default")

    def set_devices(self, devs):
        self.saved.append(devs)
        self.devices = devs


D1 = {"miot_did": "1", "mina_id": "m1", "hardware": "L17A", "name": "客厅音箱"}
D2 = {"miot_did": "2", "mina_id": "m2", "hardware": "L05C", "name": "北卧音箱"}

print("节奏本身")
p = poller_mod.Poller(Cfg(interval=1.0, devices=[D1, D2]))
check("默认按 1 秒", p._interval == 1.0, p._interval)
p2 = poller_mod.Poller(Cfg(interval=0.2))
check("设得太小也不低于 1 秒", p2._interval == 1.0, p2._interval)
check("单台没有台间间隔", p._device_gap(1) == 0.0, p._device_gap(1))
check("多台留一条防挤下限", p._device_gap(2) == poller_mod.GAP_MIN, p._device_gap(2))

print("\n安静也不放慢")
real_quiet = poller_mod.QUIET_AFTER
poller_mod.QUIET_AFTER = 0.3

st = p._device_state(D1)
check("刚建出来按正常节奏（有宽限期）", p._interval_for(D1) == 1.0, p._interval_for(D1))

st["last_heard"] = time.time() - 1.0
check("安静下来也不放慢", p._interval_for(D1) == p._interval, p._interval_for(D1))
check("放慢那档现在就是 1 秒（等于取消）",
      poller_mod.SLOW_INTERVAL == 1.0, poller_mod.SLOW_INTERVAL)
check("不会比设定值还快", p._interval_for(D1) >= p._interval, p._interval_for(D1))

# 听到一句话：立刻回到正常节奏
p.log = lambda *a, **k: None          # 测试里不用看采集日志
p._handle([{"requestId": "r-first", "time": 0, "query": "开灯",
            "answers": []}], D1)
check("一听到话就回到 1 秒", p._interval_for(D1) == 1.0, p._interval_for(D1))
check("安静标记也清了", st.get("quiet") is False, st)

# 同一条记录再报一次（小米云常重复上报）不该算「又说了话」
st["last_heard"] = time.time() - 1.0
before_heard = st["last_heard"]
p._handle([{"requestId": "r-first", "time": 0, "query": "开灯",
            "answers": []}], D1)
check("重复记录不算动静（没推进 last_heard）",
      st["last_heard"] == before_heard, st["last_heard"])
check("重复记录也不改节奏", p._interval_for(D1) == p._interval, p._interval_for(D1))

poller_mod.QUIET_AFTER = real_quiet

print("\n排期：每台按自己的时间到点")
cfg = Cfg(interval=1.0, devices=[D1])
pp = poller_mod.Poller(cfg)
calls = []


def fake_poll(dev):
    calls.append(time.time())
    return True


pp._poll_device = fake_poll
pp._refresh_token = lambda: setattr(pp, "token", "t")
pp.state["devices"] = []

started = time.time()
pp.start()
time.sleep(2.4)
pp.stop()
pp._thread.join(timeout=3)

gaps = [round(calls[i + 1] - calls[i], 2) for i in range(len(calls) - 1)]
check("两秒多里拉了 2~4 次", 2 <= len(calls) <= 4, (len(calls), gaps))
check("不是空转（间隔不小于 0.9 秒）", all(g >= 0.9 for g in gaps), gaps)
check("停止后线程退出", not pp.alive)

print("\n%d 项通过，%d 项失败" % (len(ok), len(bad)))
if bad:
    print("失败：", bad)
    sys.exit(1)
