"""管理密码的回归测试：起一个真的 HTTP 实例（临时数据目录），不依赖 HA。

要保证的：
  1. 没设密码时和以前一样，全部可访问；
  2. 设了之后，除了登录本身、/api/trace（HA 回执）、/healthz，一律 401；
  3. 密码不落明文，接口也不把哈希/签名密钥吐给前端；
  4. 输错 5 次锁 60 秒；
  5. 改密码之后，旧浏览器上的 cookie 立刻失效。

跑法：python scripts/test_auth.py
"""

import json
import os
import shutil
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix="echorosetta-auth-")
os.environ["DATA_DIR"] = TMP        # 必须在 import app.* 之前
sys.path.insert(0, ROOT)

from app import auth, main as app_main  # noqa: E402

ok, bad = [], []


def check(name, cond, detail=""):
    (ok if cond else bad).append(name)
    print(("  ok  " if cond else "  FAIL") + "  " + name + ("" if cond else "   → %s" % (detail,)))


srv = ThreadingHTTPServer(("127.0.0.1", 0), app_main.Handler)
PORT = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
BASE = "http://127.0.0.1:%d" % PORT


def call(path, method="GET", body=None, cookie=None):
    data = json.dumps(body or {}).encode() if body is not None else None
    r = urllib.request.Request(BASE + path, data=data, method=method)
    if data:
        r.add_header("Content-Type", "application/json")
    if cookie:
        r.add_header("Cookie", "%s=%s" % (auth.COOKIE, cookie))
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            code, raw, sc = resp.status, resp.read(), resp.headers.get("Set-Cookie") or ""
    except urllib.error.HTTPError as exc:
        code, raw, sc = exc.code, exc.read(), exc.headers.get("Set-Cookie") or ""
    try:
        out = json.loads(raw or b"{}")
    except Exception:
        out = {"raw": raw[:40]}
    got = sc.split(";")[0][len(auth.COOKIE) + 1:] if sc.startswith(auth.COOKIE + "=") else ""
    return code, out, got


print("\n== 1. 没设密码：跟以前一样全开 ==")
code, out, _ = call("/api/auth/state")
check("/api/auth/state 免密码", code == 200 and out.get("enabled") is False, (code, out))
code, out, _ = call("/api/status")
check("没设密码时 /api/status 直接可读", code == 200 and "poller" in out, (code, out))
code, _, _ = call("/healthz")
check("/healthz 免密码", code == 200, code)

print("\n== 2. 设密码 ==")
code, out, cookie = call("/api/auth/password", "POST", {"old": "", "new": "洛小汐-9527"})
check("第一次设密码不用旧密码", code == 200 and out.get("enabled") is True, (code, out))
check("设完直接给了新 cookie", bool(cookie), cookie)
saved = json.load(open(os.path.join(TMP, "config.json"), encoding="utf-8"))
check("存的是哈希不是明文", "pbkdf2$" in saved["auth"]["hash"]
      and "洛小汐" not in json.dumps(saved, ensure_ascii=False), saved["auth"])
check("签名密钥也存下来了", len(saved["auth"].get("secret") or "") >= 32, saved["auth"].get("secret"))

print("\n== 3. 设了密码之后：没登录什么都读不到 ==")
auth.clear_fail("127.0.0.1")
code, out, _ = call("/api/status")
check("没 cookie 的 /api/status 是 401", code == 401 and out.get("auth") is True, (code, out))
code, _, _ = call("/api/config")
check("配置也挡住", code == 401, code)
code, _, _ = call("/api/logs?n=20")
check("日志也挡住", code == 401, code)
code, _, _ = call("/api/status", cookie=cookie)
check("带上设密码时发的 cookie 就能读", code == 200, code)

print("\n== 4. 配置接口不外泄哈希 ==")
code, out, _ = call("/api/config", cookie=cookie)
check("auth 只给「设没设」", code == 200 and out["auth"] == {"enabled": True, "has_password": True}, out.get("auth"))
check("没有 hash / secret 字段",
      "hash" not in out["auth"] and "secret" not in json.dumps(out), out.get("auth"))

print("\n== 5. HA 回执不受影响 ==")
code, out, _ = call("/api/trace", "POST", {"rid": "x-1", "query": "打开北卧空调"})
check("/api/trace 免密码（HA 集成要能推进来）", code == 200 and out.get("ok"), (code, out))

print("\n== 6. 登录与限速 ==")
auth.clear_fail("127.0.0.1")
code, out, got = call("/api/auth/login", "POST", {"password": "错的"})
check("密码不对是 401", code == 401 and "不对" in out.get("error", ""), (code, out))
check("失败不给 cookie", not got, got)
for _ in range(4):
    call("/api/auth/login", "POST", {"password": "还是错的"})
code, out, _ = call("/api/auth/login", "POST", {"password": "洛小汐-9527"})
check("连错 5 次后正确密码也被锁", code == 429 and "秒后再试" in out.get("error", ""), (code, out))
auth.clear_fail("127.0.0.1")     # 解锁，接着测正常登录
code, out, got = call("/api/auth/login", "POST", {"password": "洛小汐-9527"})
check("密码对了发 cookie", code == 200 and bool(got), (code, out, got))
code, _, _ = call("/api/status", cookie=got)
check("拿这张 cookie 能读状态", code == 200, code)

print("\n== 7. 改密码后旧 cookie 失效 ==")
code, out, cookie2 = call("/api/auth/password", "POST",
                          {"old": "洛小汐-9527", "new": "第二个密码"}, cookie=got)
check("改密码要旧密码", code == 200 and out.get("enabled") is True, (code, out))
code, _, _ = call("/api/status", cookie=got)
check("改密码后旧 cookie 立刻失效", code == 401, code)
code, _, _ = call("/api/status", cookie=cookie2)
check("新 cookie 可用（当前浏览器不用重登）", code == 200, code)

print("\n== 8. 旧密码不对 / 退出登录 / 关闭密码 ==")
code, out, _ = call("/api/auth/password", "POST", {"old": "错的", "new": "再改一次"}, cookie=cookie2)
check("旧密码不对就改不了", code == 401, (code, out))
code, _, got = call("/api/auth/logout", "POST", {}, cookie=cookie2)
check("退出登录清 cookie", code == 200 and got == "", got)
code, _, _ = call("/api/status")
check("退出后浏览器没有 cookie，自然读不到", code == 401, code)
code, out, _ = call("/api/auth/password", "POST", {"old": "第二个密码", "new": ""})
check("传空新密码 = 关闭", code == 200 and out.get("enabled") is False, (code, out))
code, _, _ = call("/api/status")
check("关掉之后又是全开", code == 200, code)

print("\n== 9. 密码长度校验 ==")
code, out, _ = call("/api/auth/password", "POST", {"old": "", "new": "123"})
check("少于 4 位设不了", code == 400, (code, out))

srv.shutdown()
shutil.rmtree(TMP, ignore_errors=True)
print("\n%d 项通过，%d 项失败" % (len(ok), len(bad)))
if bad:
    print("失败：", bad)
    sys.exit(1)
