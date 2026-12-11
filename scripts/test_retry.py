"""采集器「网络抖动」处理的回归测试：不装 HA，纯标准库。

日志里一天十几条 `[Errno 101] Network unreachable` / `[Errno -3] Try again`，
看着像服务坏了，其实多半是容器没有 IPv6 路由、DNS 又同时返回 AAAA，或者
DNS 服务器打了个嗝。这里守住四件事：

  1. 瞬时错误先自己重试（0.35s / 0.9s），重试成功就当没发生；
  2. 只有值得重试的才重试：4xx、业务错误、JSON 坏了都不该白试三遍；
  3. 读超时只再给一次机会 —— 二维码长轮询的「超时」是正常状态，不能翻倍等；
  4. 连接只走 IPv4，别让 v6 那次必然失败的尝试盖掉真正的错误；
  5. 失败分级：第一次 warn，连续 3 次才 error，恢复时记一条 info。

跑法：python scripts/test_retry.py
"""

import errno
import os
import socket
import ssl
import sys
import tempfile
import time
import urllib.error

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix="echorosetta-retry-")
os.environ["DATA_DIR"] = TMP          # 必须在 import app.* 之前
sys.path.insert(0, ROOT)

from app import poller as poller_mod  # noqa: E402
from app import xiaomi  # noqa: E402

ok, bad = [], []


def check(name, cond, detail=""):
    (ok if cond else bad).append(name)
    print(("  ok  " if cond else "  FAIL") + "  " + name + ("" if cond else "   → %s" % (detail,)))


# ---------- 假的 opener ----------
class Resp:
    headers = {}

    def __init__(self, body):
        self.body = body

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeOpener:
    """按剧本依次抛异常 / 返回响应，并记下被调了几次。"""

    def __init__(self, script):
        self.script = list(script)
        self.calls = 0

    def open(self, req, timeout=None):
        self.calls += 1
        item = self.script.pop(0) if self.script else self.last
        self.last = item
        if isinstance(item, BaseException):
            raise item
        return Resp(item)


def with_opener(script):
    fo = FakeOpener(script)
    xiaomi._OPENER = fo
    return fo


def net_err(code=errno.ENETUNREACH, msg="Network unreachable"):
    # 别用 os.strerror：Windows 上没有 ENETUNREACH，会变成 "Unknown error"
    return urllib.error.URLError(OSError(code, msg))


xiaomi.RETRY_DELAYS = (0, 0)          # 别真等 0.35 秒
_x_sleep = xiaomi.time.sleep
xiaomi.time.sleep = lambda *a, **k: None   # 连随机抖动也跳过

# ---------- 1. 瞬时错误重试后成功 ----------
seen = []
fo = with_opener([net_err(), b'{"ok":1}'])
body, _ = xiaomi._get("https://x/y", "cid", on_retry=lambda e, n, d: seen.append((n, d)))
check("第一次 ENETUNREACH、第二次成功 → 拿到数据", body == b'{"ok":1}', body)
check("只重试了一次", fo.calls == 2, fo.calls)
check("on_retry 收到第 1 次重试", seen and seen[0][0] == 1, seen)

# ---------- 2. 三次全失败就抛 ----------
fo = with_opener([net_err(), net_err(), net_err()])
try:
    xiaomi._get("https://x/y", "cid")
    raised = None
except Exception as exc:
    raised = exc
check("一直失败 → 抛出去（交给上层）", isinstance(raised, urllib.error.URLError), raised)
check("最多试 3 次，不多试", fo.calls == 3, fo.calls)

# ---------- 3. 不该重试的别重试 ----------
fo = with_opener([urllib.error.HTTPError("https://x", 404, "Not Found", {}, None)])
try:
    xiaomi._get("https://x/y", "cid")
except urllib.error.HTTPError:
    pass
check("404 只试一次", fo.calls == 1, fo.calls)

fo = with_opener([ValueError("bad json")])
try:
    xiaomi._get("https://x/y", "cid")
except ValueError:
    pass
check("解析类错误只试一次", fo.calls == 1, fo.calls)

fo = with_opener([urllib.error.HTTPError("https://x", 503, "busy", {}, None)])
try:
    xiaomi._get("https://x/y", "cid")
except urllib.error.HTTPError:
    pass
check("503 值得重试", fo.calls == 3, fo.calls)

fo = with_opener([urllib.error.HTTPError("https://x", 429, "slow down", {}, None)])
try:
    xiaomi._get("https://x/y", "cid")
except urllib.error.HTTPError:
    pass
check("429 值得重试", fo.calls == 3, fo.calls)

# ---------- 4. 超时只多试一次 ----------
fo = with_opener([socket.timeout("timed out"), socket.timeout("timed out")])
try:
    xiaomi._get("https://x/y", "cid")
except Exception:
    pass
check("读超时总共只试 2 次（别把一轮拖长）", fo.calls == 2, fo.calls)

fo = with_opener([b"data"])
xiaomi._get("https://x/y", "cid", tries=1)
check("tries=1 时一次就够（二维码长轮询）", fo.calls == 1, fo.calls)

# ---------- 5. retryable 的判定 ----------
check("gaierror 可重试", xiaomi.retryable(urllib.error.URLError(socket.gaierror(-3, "Try again"))))
check("ENETUNREACH 可重试", xiaomi.retryable(net_err()))
check("ECONNRESET 可重试", xiaomi.retryable(OSError(errno.ECONNRESET, "reset")))
check("弱证书可重试（换节点可能就好）", xiaomi.retryable(ssl.SSLError("EE certificate key too weak")))
check("URL 写错不重试", not xiaomi.retryable(urllib.error.URLError("unknown url type: ftp")))
check("EACCES 这种不重试", not xiaomi.retryable(OSError(errno.EACCES, "denied")))

# ---------- 6. 只走 IPv4 ----------
real_gai, real_sock = socket.getaddrinfo, socket.socket
tried = []


class FakeSock:
    def __init__(self, af, st, pr):
        self.af = af

    def settimeout(self, t):
        pass

    def bind(self, a):
        pass

    def connect(self, sa):
        tried.append((self.af, sa[0]))

    def close(self):
        pass


def fake_gai(host, port, *a, **k):
    return [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.2.3.4", port)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.2.3.5", port)),
        (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("240e::1", port, 0, 0)),
    ]


socket.getaddrinfo = fake_gai
socket.socket = FakeSock
try:
    conn = xiaomi._V4Connection("userprofile.mina.mi.com", 443)
    conn._connect_v4(("userprofile.mina.mi.com", 443), timeout=5)
finally:
    socket.getaddrinfo, socket.socket = real_gai, real_sock
check("有 A 记录时只连 v4，不碰 AAAA", tried and all(af == socket.AF_INET for af, _ in tried), tried)
check("v4 第一个地址就连上了", tried and tried[0][1] == "1.2.3.4", tried)

tried.clear()
socket.getaddrinfo = lambda host, port, *a, **k: [
    (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("240e::1", port, 0, 0))]
socket.socket = FakeSock
try:
    conn = xiaomi._V4Connection("v6only.example", 443)
    conn._connect_v4(("v6only.example", 443), timeout=5)
finally:
    socket.getaddrinfo, socket.socket = real_gai, real_sock
check("只有 AAAA 时仍能用 v6（别把纯 v6 环境弄坏）",
      tried and tried[0][0] == socket.AF_INET6, tried)

# ---------- 7. token 失效不能再「静默成功」 ----------
def fake_get_json(obj):
    import json
    raw = json.dumps(obj).encode()

    def _f(url, client_id, timeout=None, headers=None, tries=None, on_retry=None):
        return raw, {}
    return _f


real_get = xiaomi._get
xiaomi._get = fake_get_json({"code": 401, "message": "auth failed"})
try:
    xiaomi.conversations("u", "t", "c", "m", "L17A")
    err = None
except Exception as exc:
    err = exc
check("接口回 code=401 要报错，不能当成「没人说话」",
      isinstance(err, xiaomi.XiaomiError) and "401" in str(err), err)

xiaomi._get = fake_get_json({"code": 0, "data": '{"records":[{"requestId":"r1"}]}'})
recs = xiaomi.conversations("u", "t", "c", "m", "L17A")
check("正常返回照样能取到记录", len(recs) == 1 and recs[0]["requestId"] == "r1", recs)

xiaomi._get = fake_get_json({"code": 0, "data": "not json"})
try:
    xiaomi.conversations("u", "t", "c", "m", "L17A")
    err = None
except Exception as exc:
    err = exc
check("data 不是 JSON 也算业务错误", isinstance(err, xiaomi.XiaomiError), err)
xiaomi._get = real_get

# ---------- 8. 日志分级 ----------
class Cfg:
    user_id, pass_token, client_id = "u", "p", "c"
    devices = []

    def get(self, *a, **kw):
        return kw.get("default")


p = poller_mod.Poller(Cfg())
lines = []
p.log = lambda msg, level="info": lines.append((level, msg))

p._error("boom", None, 1)
p._error("boom", None, 2)
check("第一次失败只 warn，第二次静默", [l[0] for l in lines] == ["warn"], lines)
p._error("boom", None, 3)
check("连续第 3 次才 error", lines[-1][0] == "error", lines)
n = len(lines)
p._error("boom", None, 4)
p._error("boom", None, 29)
check("第 4~29 次不再刷", len(lines) == n, lines)
p._error("boom", None, 30)
check("第 30 次再提醒一次", len(lines) == n + 1, lines)

# ---------- 9. 重试提示去重 ----------
lines.clear()
p._retry_logged = 0
p._retry_note(net_err(), 1, None)
p._retry_note(net_err(), 1, None)
check("「网络抖了一下」10 分钟内只记一条", len(lines) == 1 and lines[0][0] == "info", lines)
check("提示里是干净的 errno，不带 <urlopen error …>",
      "Network unreachable" in lines[0][1] and "urlopen" not in lines[0][1], lines)

# ---------- 10. 失败计数与恢复 ----------
dev = {"name": "客厅", "miot_did": "1", "mina_id": "m", "hardware": "L17A"}
p.cfg.devices = [dev]
lines.clear()


def boom(*a, **k):
    raise xiaomi.XiaomiError("登录态失效（code=10015）")


real_conv = xiaomi.conversations
xiaomi.conversations = boom
p._poll_device(dev)
st = p._device_state(dev)
check("失败一次记 fails=1", st.get("fails") == 1, st)
check("业务错误会要求换 token", p._biz_error is True, p._biz_error)
p._poll_device(dev)
p._poll_device(dev)
check("连续三次 → 一条 warn + 一条 error",
      [l[0] for l in lines] == ["warn", "error"], lines)

xiaomi.conversations = lambda *a, **k: []
p._poll_device(dev)
check("成功一次就把 fails 清零", p._device_state(dev).get("fails") == 0, p._device_state(dev))
check("恢复时记一条 info", lines[-1][0] == "info" and "已恢复" in lines[-1][1], lines[-1])

# ---------- 11. code=999：同轮重试躲过去，躲不过就跳过本轮 ----------
calls = {"n": 0}


def flaky_once(*a, **k):
    calls["n"] += 1
    if calls["n"] == 1:
        raise xiaomi.XiaomiError("拉对话失败（code=999）")
    return []


lines.clear()
xiaomi.conversations = flaky_once
st = p._device_state(dev)
st["fails"] = 0
st["flaky"] = 0
st["ok"] = None
p._biz_error = False
res = p._poll_device(dev)
check("999 后立刻重发一次就拿到（约 13% 的请求会撞上，这层重试不能删）",
      res == "ok" and calls["n"] == 2, (res, calls))
check("抖动被重试躲过去：不写日志、不算失败、不计数",
      lines == [] and st.get("fails") == 0 and st.get("flaky") == 0, (lines, st))
check("抖动不要求换 token", p._biz_error is False, p._biz_error)

# 连撞三次：这一轮跳过，但也不算失败、不换 token
calls["n"] = 0


def flaky_always(*a, **k):
    calls["n"] += 1
    raise xiaomi.XiaomiError("拉对话失败（code=999）")


xiaomi.conversations = flaky_always
before = p.state["flaky"]
lines.clear()
res = p._poll_device(dev)
check("连撞三次才跳过本轮", res == "flaky" and calls["n"] == 3, (res, calls))
check("跳过也不算这台失败", st.get("fails") == 0, st)
check("跳过不要求换 token", p._biz_error is False, p._biz_error)
check("单次抖动不写日志（约 13% 的请求都会撞上，报了就是刷屏）", lines == [], lines)
check("跳过单独计数", st.get("flaky") == 1 and p.state["flaky"] == before + 1,
      (st.get("flaky"), p.state["flaky"], before))
check("界面别变红", st.get("ok") is not False, st.get("ok"))
check("开始计时", float(st.get("flaky_since") or 0) > 0, st.get("flaky_since"))

lines.clear()
p._poll_device(dev)
check("抖到第二轮还不报（还没到 4 秒）", lines == [], lines)
check("但计数照样累加", st.get("flaky") == 2, st.get("flaky"))

# 抖过 4 秒还没好：才记一条，而且不写次数
st["flaky_since"] = time.time() - 5
lines.clear()
p._poll_device(dev)
check("抖动超过 4 秒才记一条 info",
      [l[0] for l in lines] == ["info"] and "超过 4 秒" in lines[0][1], lines)
check("日志里不写次数", "累计" not in lines[0][1] and "次" not in lines[0][1], lines[0][1])

lines.clear()
p._poll_device(dev)
check("一次抖动只记一条，报过就不再刷", lines == [], lines)

# 恢复：计时清零，下次抖重新算
xiaomi.conversations = lambda *a, **k: []      # 桩成「拉到了但没新记录」
p._poll_device(dev)
check("恢复后清掉抖动计时", st.get("flaky_since") == 0 and st.get("flaky_loud") is False,
      (st.get("flaky_since"), st.get("flaky_loud")))

xiaomi.conversations = flaky_always
lines.clear()
p._poll_device(dev)
check("恢复后再抖：重新计时，不立刻报", lines == [], lines)

# 非 999 的业务错误：一次就记错，并要求换 token
calls["n"] = 0


def biz(*a, **k):
    calls["n"] += 1
    raise xiaomi.XiaomiError("登录态失效（code=10015）")


xiaomi.conversations = biz
p._biz_error = False
st["fails"] = 0            # 从头算：第一次真失败该记 warn
lines.clear()
res = p._poll_device(dev)
check("token 失效这类只试一次", calls["n"] == 1 and res == "fail", (calls, res))
check("真业务错误仍要求换 token", p._biz_error is True, p._biz_error)
check("真业务错误记 warn", [l[0] for l in lines] == ["warn"], lines)
xiaomi.conversations = real_conv

# ---------- 12. 只有一台到点 + 抖动，不算「所有音箱都失败」 ----------
dev2 = {"name": "北卧", "miot_did": "2", "mina_id": "m2", "hardware": "L05C"}
p.cfg.devices = [dev, dev2]
p._device_state(dev)["fails"] = 0
p._device_state(dev2)["fails"] = 0
check("都健康时不算全体失败", p._all_devices_failing([dev, dev2]) is False, "")
p._device_state(dev)["fails"] = 1
check("只有一台失败 → 不算全体失败", p._all_devices_failing([dev, dev2]) is False, "")
p._device_state(dev2)["fails"] = 2
check("两台都在连续失败里 → 才算", p._all_devices_failing([dev, dev2]) is True, "")
check("没有音箱时不算", p._all_devices_failing([]) is False, "")
p._device_state(dev)["fails"] = 0
p._device_state(dev2)["fails"] = 0
p.cfg.devices = [dev]

# ---------- 收尾 ----------
xiaomi.time.sleep = _x_sleep
print("\n%d 项通过，%d 项失败" % (len(ok), len(bad)))
sys.exit(1 if bad else 0)
