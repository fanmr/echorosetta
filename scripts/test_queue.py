"""Webhook 重试队列的回归测试：不装 HA，纯标准库。

推送失败以前是直接扔掉的。可失败的大头是「HA 正在重启」（40~60 秒）和
「网络抖一下」（几秒）—— 这点时间足够补上，而「打开灯」扔了就真的没执行。

这里守住七件事：
  1. 推送失败进队列，同一条不重复入队；
  2. 记录本身就旧的（HA 挂了好几分钟）不补推 —— 突然执行几分钟前的话更吓人；
  3. 队头没推成功，后面的不许插队（否则「开灯」失败、「关灯」成功，
     重试时反了顺序就成「关了又开」）；
  4. 失败按 1/2/5/10/20/30 秒退避，试满 6 次放弃；
  5. 等太久（3 分钟）的清掉，别卡住后面；
  6. 落盘，重启后捡回来；
  7. 补推带 `_retry`，HA 那边据此把 rid 去重窗口从 60 秒拉到 10 分钟。

跑法：python scripts/test_queue.py
"""

import json
import os
import sys
import tempfile
import threading
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix="echorosetta-queue-")
os.environ["DATA_DIR"] = TMP          # 必须在 import app.* 之前
sys.path.insert(0, ROOT)

from app import poller as poller_mod  # noqa: E402

ok, bad = [], []


def check(name, cond, detail=""):
    (ok if cond else bad).append(name)
    print(("  ok  " if cond else "  FAIL") + "  " + name + ("" if cond else "   → %s" % (detail,)))


class Cfg:
    user_id, pass_token, client_id = "u", "p", "c"

    def __init__(self, webhook=None):
        self.wh = webhook if webhook is not None else {
            "enabled": True, "url": "http://127.0.0.1:8123/api/webhook/x", "timeout": 8}
        self.devices = []

    def get(self, *a, **kw):
        if a[:2] == ("sinks", "webhook"):
            return self.wh
        if a[:2] == ("poller", "interval"):
            return 1.0
        return kw.get("default")


def rec(rid, q="打开北卧灯", t=None):
    return {"rid": rid, "query": q, "answer": "", "t": t or time.strftime("%Y-%m-%dT%H:%M:%S")}


class Net:
    """假的推送：记下调用，按 fail 决定成不成。"""

    def __init__(self, fail=True):
        self.fail = fail
        self.calls = []

    def __call__(self, item, wh=None, retry=0):
        self.calls.append((item.get("rid"), retry))
        if self.fail:
            raise OSError("connection refused")


def fresh(name=""):
    """新建采集器并清掉盘上的队列，免得上一个用例的残留串味。"""
    try:
        os.remove(os.path.join(TMP, "queue.json"))
    except FileNotFoundError:
        pass
    p = poller_mod.Poller(Cfg())
    net = Net()
    p.push = net
    return p, net


print("失败进队列")
p, net = fresh()
p._push(rec("r1"))
check("推送失败后进队列", len(p._queue) == 1, p._queue)
check("state 里也记了条数", p.state["queue"] == 1, p.state.get("queue"))
check("落盘了", os.path.exists(p._queue_path()))
p._push(rec("r1"))
check("同一条再失败不重复入队", len(p._queue) == 1, p._queue)

print("\n太旧的不补")
old = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(time.time() - 400))
p._push(rec("r-old", t=old))
check("记录本身超过 3 分钟 → 不入队", len(p._queue) == 1, [q["item"]["rid"] for q in p._queue])
check("计入丢弃", p._queue_dropped == 1, p._queue_dropped)

print("\n没到点不推")
p._queue[0]["next_try"] = time.time() + 10
before = len(net.calls)          # 前面 _push 也调过 push，只看 drain 新增的
p._queue_drain()
check("退避期间不发请求", len(net.calls) == before, net.calls[before:])

print("\n到点补推成功")
net.fail = False
p._queue[0]["next_try"] = time.time() - 1
p._queue_drain()
check("成功后出队", p._queue == [], p._queue)
check("补推带 _retry=1", net.calls[-1] == ("r1", 1), net.calls)
check("state 归零", p.state["queue"] == 0, p.state["queue"])

print("\n队头阻塞")
p2, net2 = fresh()
p2._queue_add(rec("a"))
p2._queue_add(rec("b"))
p2._queue[0]["next_try"] = time.time() + 10     # 队头还在退避
p2._queue[1]["next_try"] = time.time() - 1      # 第二条已经到点
p2._queue_drain()
check("队头没到点，后面不许插队", net2.calls == [], net2.calls)
net2.fail = False
p2._queue[0]["next_try"] = time.time() - 1
p2._queue_drain()
check("队头放行后按顺序推", [c[0] for c in net2.calls] == ["a", "b"], net2.calls)

print("\n退避与放弃")
p3, net3 = fresh()
p3._queue_add(rec("x"))
p3._queue[0]["next_try"] = time.time() - 1
p3._queue_drain()
check("失败一次 tries=1", p3._queue[0]["tries"] == 1, p3._queue[0]["tries"])
gap = p3._queue[0]["next_try"] - time.time()
check("退避到 2 秒后（不是死循环重试）", 1.0 < gap <= 2.5, round(gap, 2))
for _ in range(poller_mod.QUEUE_TRIES):
    if not p3._queue:
        break
    p3._queue[0]["next_try"] = time.time() - 1
    p3._queue_drain()
check("试满 6 次就放弃", p3._queue == [], p3._queue)
check("放弃也计入丢弃", p3._queue_dropped >= 1, p3._queue_dropped)

print("\n过期清理")
p4, _ = fresh()
p4._queue_add(rec("t1"))
p4._queue_add(rec("t2"))
p4._queue[0]["first"] = time.time() - 400       # 队头等太久了
p4._queue_drain()
check("过期的队头被清掉，不卡住后面", [q["item"]["rid"] for q in p4._queue] == ["t2"],
      [q["item"]["rid"] for q in p4._queue])

print("\n上限淘汰")
p5, _ = fresh()
for i in range(poller_mod.QUEUE_MAX + 3):
    p5._queue_add(rec("m%d" % i))
check("最多留 %d 条" % poller_mod.QUEUE_MAX, len(p5._queue) == poller_mod.QUEUE_MAX,
      len(p5._queue))
check("丢的是最老的", p5._queue[0]["item"]["rid"] == "m3", p5._queue[0]["item"]["rid"])

print("\n落盘与恢复")
p6, _ = fresh()
p6._queue_add(rec("keep1"))
p6._queue_add(rec("keep2"))
p7 = poller_mod.Poller(Cfg())
check("重启后补回 2 条", [q["item"]["rid"] for q in p7._queue] == ["keep1", "keep2"],
      [q["item"]["rid"] for q in p7._queue])
check("恢复后立刻可推（不等退避）",
      all(q["next_try"] <= time.time() for q in p7._queue))

print("\n盘上是旧数据")
p8, _ = fresh()
with open(os.path.join(TMP, "queue.json"), "w", encoding="utf-8") as f:
    json.dump([{"item": rec("stale"), "tries": 0,
                "next_try": 0, "first": time.time() - 900}], f)
p8b = poller_mod.Poller(Cfg())
check("停了很久的旧队列不会捡回来执行", p8b._queue == [], p8b._queue)

print("\n重试线程")
p9, net9 = fresh()
net9.fail = False
p9._queue_add(rec("auto"))
p9._queue[0]["next_try"] = time.time() - 1
p9._stop.clear()
t = threading.Thread(target=p9._queue_loop, daemon=True)
t.start()
for _ in range(30):
    if not p9._queue:
        break
    time.sleep(0.1)
p9._stop.set()
t.join(2)
check("线程能自动把队列推空", p9._queue == [] and net9.calls, (p9._queue, net9.calls))

print("\n请求体里的 _retry")
captured = {}


class FakeResp:
    def read(self):
        return b"ok"


def fake_urlopen(req, timeout=None):
    captured["body"] = json.loads(req.data.decode("utf-8"))
    return FakeResp()


real_urlopen = urllib.request.urlopen
urllib.request.urlopen = fake_urlopen
try:
    p10 = poller_mod.Poller(Cfg())
    p10.push(rec("r-http"), None, retry=3)
    check("补推的请求体带 _retry=3", captured["body"].get("_retry") == 3,
          captured["body"].get("_retry"))
    p10.push(rec("r-http2"), None)
    check("首次推送不带 _retry", "_retry" not in captured["body"], captured["body"])
    check("两种都带 _collector（HA 靠它找回执地址）",
          "_collector" in captured["body"])
finally:
    urllib.request.urlopen = real_urlopen

print("\n集成侧窗口")
init_path = os.path.join(ROOT, "custom_components", "echorosetta", "__init__.py")
src = open(init_path, encoding="utf-8").read()
check("补推窗口比常规窗口长", "RID_TTL_RETRY = 600" in src)
check("按 _retry 选窗口", 'rid_ttl = RID_TTL_RETRY if payload.get("_retry") else RID_TTL' in src)

print()
print("通过 %d 项" % len(ok) + ("" if not bad else "，失败 %d 项：%s" % (len(bad), "、".join(bad))))
sys.exit(1 if bad else 0)
