"""采集器「自报地址」的回归测试：不装 HA，纯标准库。

以前 HA 那边只能靠 webhook 的来源 IP + 猜两个端口（19991 / 8080）找采集器，
换个端口、挂个反代就断。现在采集器每次推 webhook 都把自己的端口和候选地址
塞进 `_collector`，HA 照着发就行。这里守住三件事：

  1. 报上去的端口就是自己监听的端口（容器里 8080，不是宿主机的 19991）；
  2. 地址只留「协议 + 主机 + 端口」，路径、账号密码、非 http(s) 都清掉；
  3. 真正推出去的那条请求体里确实带上了 `_collector`，而落盘的记录不带。

跑法：python scripts/test_net.py
"""

import json
import os
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix="echorosetta-net-")
os.environ["DATA_DIR"] = TMP
sys.path.insert(0, ROOT)

from app import net  # noqa: E402
from app.config import Config  # noqa: E402
from app.poller import Poller  # noqa: E402

ok, bad = [], []


def check(name, cond, detail=""):
    (ok if cond else bad).append(name)
    print(("  ok  " if cond else "  FAIL") + "  " + name + ("" if cond else "   → %s" % (detail,)))


# ---------- 1. 报什么 ----------
meta = net.collector_meta("http://192.168.11.142:8123/api/webhook/abc")
check("报上自己的监听端口", meta.get("port") == net.PORT, meta)
check("至少给一个候选地址", bool(meta.get("urls")), meta)
check("端口跟着端口走，不是写的 19991", str(net.PORT) in (meta["urls"][0].split(":")[-1] if meta["urls"] else ""),
      meta.get("urls"))
check("地址里没有 /api/trace 之类的路径", all("/" not in u.split("://", 1)[-1] for u in meta["urls"]),
      meta.get("urls"))
check("最多只报 4 个", len(meta["urls"]) <= net.MAX_URLS, meta)

# 设了 PUBLIC_URL 就排第一（反代 / 跨网段时的救星）
net.PUBLIC_URL = "https://echo.example.com:8443/some/path"
m2 = net.collector_meta("http://192.168.11.142:8123/api/webhook/abc")
check("PUBLIC_URL 排第一且清掉了路径", m2["urls"][0] == "https://echo.example.com:8443", m2)
net.PUBLIC_URL = ""

# ---------- 2. 清理 ----------
check("带账号密码的地址丢掉", net._clean("http://u:p@1.2.3.4:80") == "", net._clean("http://u:p@1.2.3.4:80"))
check("不是 http(s) 的丢掉", net._clean("ftp://1.2.3.4:21") == "", net._clean("ftp://1.2.3.4:21"))
check("没写协议时补 http", net._clean("192.168.1.5:19991") == "http://192.168.1.5:19991",
      net._clean("192.168.1.5:19991"))
check("路径和尾斜杠都去掉", net._clean("http://192.168.1.5:19991/api/trace/") == "http://192.168.1.5:19991",
      net._clean("http://192.168.1.5:19991/api/trace/"))
check("空值不报错", net._clean("") == "" and net._clean(None) == "")

# ---------- 3. 真推一条，看请求体 ----------
got = {}


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):          # noqa: N802
        n = int(self.headers.get("Content-Length") or 0)
        got["body"] = json.loads(self.rfile.read(n).decode("utf-8"))
        got["path"] = self.path
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *a):
        pass


srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
port = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()

cfg = Config()
poller = Poller(cfg)
item = {"rid": "n-1", "query": "打开客厅灯", "answer": "好的",
        "device": {"name": "客厅音箱", "miot_did": "1177303034"}}
poller.push(item, {"url": "http://127.0.0.1:%d/api/webhook/x" % port, "timeout": 5})
srv.shutdown()

body = got.get("body") or {}
col = body.get("_collector") or {}
check("推送请求确实带上了 _collector", isinstance(col, dict) and bool(col), body)
check("报的端口与自己的端口一致", col.get("port") == net.PORT, col)
check("原记录字段一个不少", body.get("rid") == "n-1" and body.get("query") == "打开客厅灯", body)
check("推送成功后计数 +1", poller.state["pushed"] == 1, poller.state)
check("落盘的记录里没有 _collector（只有请求体带）", "_collector" not in item, item)

print("\n%d 项通过，%d 项失败" % (len(ok), len(bad)))
if bad:
    print("失败：", bad)
    sys.exit(1)
