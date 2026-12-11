"""HTTP 服务：静态页面 + JSON API（标准库，无第三方依赖）。"""

import ipaddress
import json
import os
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import __version__, auth, net, trace, updater, xiaomi
from .config import Config, DATA_DIR
from .poller import Poller

STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
PORT = net.PORT

MIME = {".html": "text/html; charset=utf-8", ".js": "application/javascript; charset=utf-8",
        ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml",
        ".png": "image/png", ".ico": "image/x-icon"}

cfg = Config()
poller = Poller(cfg)


class QRSession:
    """一次扫码登录会话（后台线程长轮询）。"""

    def __init__(self):
        self.lock = threading.RLock()
        self.state = "idle"       # idle|waiting|done|expired|error
        self.qr = ""
        self.message = ""
        self.client_id = ""
        self.expires_at = 0
        self.user_id = ""
        self._png = b""
        self._thread = None

    def png(self):
        with self.lock:
            if self._png:
                return self._png
            url, cid = self.qr, self.client_id
        if not url:
            return b""
        data = xiaomi.qr_image(url, cid)     # 二维码由小米生成，这里只做转交
        with self.lock:
            self._png = data
        return data

    def start(self):
        with self.lock:
            if self.state == "waiting" and self.expires_at > time.time():
                return {"qr": self.qr, "expires_in": int(self.expires_at - time.time())}
            self.client_id = xiaomi.new_client_id()
            info = xiaomi.qr_start(self.client_id)
            self.qr = info["qr"]
            self._png = b""
            self.expires_at = info["expires_at"]
            self.state = "waiting"
            self.message = ""
            self.user_id = ""
        self._thread = threading.Thread(target=self._loop, args=(info["lp"], self.client_id),
                                        daemon=True, name="qr")
        self._thread.start()
        return {"qr": self.qr, "expires_in": info["timeout"]}

    def _loop(self, lp, client_id):
        poller.log("开始等待扫码")
        while time.time() < self.expires_at:
            try:
                st, data = xiaomi.qr_poll(lp, client_id, wait=25)
            except Exception as exc:
                with self.lock:
                    self.state = "error"
                    self.message = str(exc)[:160]
                poller.log("扫码轮询出错：%s" % exc, "error")
                return
            if st == "done" and data:
                try:
                    out = xiaomi.finish_qr(data, client_id)
                    cfg.set_user(out["user_id"], out["pass_token"], client_id)
                    with self.lock:
                        self.state = "done"
                        self.user_id = out["user_id"]
                    poller.log("扫码登录成功，账号 %s" % out["user_id"])
                    poller.token = None
                except Exception as exc:
                    with self.lock:
                        self.state = "error"
                        self.message = str(exc)[:160]
                    poller.log("登录收尾失败：%s" % exc, "error")
                return
            if data and data.get("error"):
                with self.lock:
                    self.message = data["error"]
        with self.lock:
            if self.state == "waiting":
                self.state = "expired"
                self.message = "二维码已过期，请刷新"
        poller.log("二维码过期", "warn")

    def snapshot(self):
        with self.lock:
            return {"state": self.state, "message": self.message,
                    "expires_in": max(0, int(self.expires_at - time.time())),
                    "user_id": self.user_id}


qr = QRSession()

# 这些路径不需要管理密码：登录本身、HA 回执
AUTH_OPEN = ("/api/auth/state", "/api/auth/login", "/api/auth/logout", "/api/trace")


def auth_login(password, ip):
    """校验密码 → 发 cookie。返回值直接回给前端。"""
    wait = auth.wait_left(ip)
    if wait:
        return 429, {"error": "输错太多次，%d 秒后再试" % wait, "wait": wait}
    if not cfg.auth_enabled:
        return 400, {"error": "还没设置管理密码"}
    if not auth.verify(password, cfg.auth_hash):
        left = auth.record_fail(ip)
        if not left:
            return 429, {"error": "输错太多次，%d 秒后再试" % auth.FAIL_WAIT,
                         "wait": auth.FAIL_WAIT}
        return 401, {"error": "密码不对（还可以试 %d 次）" % left}
    auth.clear_fail(ip)
    return 200, {"ok": True, "days": auth.DAYS,
                 "cookie": auth.issue(cfg.auth_secret(), cfg.auth_hash)}


def auth_password(old, new, ip):
    """设置 / 修改 / 关闭管理密码（new 传空 = 关闭）。"""
    if cfg.auth_enabled:
        wait = auth.wait_left(ip)
        if wait:
            return 429, {"error": "输错太多次，%d 秒后再试" % wait}
        if not auth.verify(old, cfg.auth_hash):
            auth.record_fail(ip)
            return 401, {"error": "当前密码不对"}
        auth.clear_fail(ip)

    new = (new or "").strip()
    if not new:
        if not cfg.auth_enabled:
            return 400, {"error": "密码是空的"}
        cfg.set_auth("", enabled=False)
        poller.log("管理密码已关闭")
        return 200, {"ok": True, "enabled": False}

    if len(new) < 4:
        return 400, {"error": "密码太短，至少 4 位"}
    if len(new) > 128:
        return 400, {"error": "密码太长了"}

    was = cfg.auth_enabled
    cfg.set_auth(auth.hash_password(new), enabled=True)
    poller.log("管理密码已%s" % ("修改" if was else "设置"))
    # 改完顺手换一张新 cookie，当前浏览器不用再输一次
    return 200, {"ok": True, "enabled": True,
                 "cookie": auth.issue(cfg.auth_secret(), cfg.auth_hash)}


def _device_rows():
    """配置里选中的音箱 + 运行状态，给状态页和设备页共用。"""
    runtime = {r.get("miot_did"): r for r in poller.snapshot().get("devices") or []}
    rows = []
    for d in cfg.devices:
        r = runtime.get(d["miot_did"]) or {}
        rows.append({**d,
                     "ok": r.get("ok"),
                     "last_ok": r.get("last_ok", 0),
                     "last_error": r.get("last_error", ""),
                     "records": r.get("records", 0),
                     # 这台现在多久拉一次（正常就是设定值），界面上标出来，
                     # 免得用户看到「设的 1 秒」以为没生效
                     "interval": r.get("interval", 0),
                     "quiet": bool(r.get("quiet"))})
    return rows


def api_status():
    devices = _device_rows()
    snap = poller.snapshot()

    # 最近几条挂上 HA 的回执：界面要画「听到 → 小爱回 → 有没有接管 → 动了谁 →
    # 成没成」整条线。回执是 HA 主动 POST 回来的，比记录晚 1~5 秒到；那会儿
    # last_record 可能已经换成下一句了，所以按 rid 挂到「最近几条」上再挑。
    def _with_trace(rec):
        if not isinstance(rec, dict):
            return rec
        rec = dict(rec)
        rec["trace"] = trace.get(rec.get("rid"))
        return rec

    snap["last_record"] = _with_trace(snap.get("last_record"))
    recent = [_with_trace(r) for r in (snap.get("recent") or [])]
    snap["recent"] = list(reversed(recent[-3:]))     # 新的在前，界面按时间倒序看
    return {
        "logged_in": bool(cfg.user_id and cfg.pass_token),
        "user_id": cfg.user_id,
        "devices": devices,
        # 0.3.x 的字段，留着不碍事；新前端只读 devices
        "device": devices[0] if devices else {},
        "poller": snap,
        "config": cfg.masked(),
        "qr": qr.snapshot(),
        "data_dir": DATA_DIR,
    }


# 日志里念动作时用的人话（和状态页同一套）
_HA_VERB = {"on": "打开", "start": "启动", "off": "关闭", "play": "播放",
            "pause": "暂停", "resume": "继续", "charge": "回充"}

# 没接管不全是「问题」：米家设备本来就交给小爱、闲聊本来就没有动作，这类回执
# 每句都会来一条，全写进日志只会把有用的内容顶掉。只留值得看一眼的那几种。
_HA_WHY = {
    "unsupported": ("warn", "这个设备不支持该动作"),
    "entity_missing": ("warn", "这台设备在 HA 里找不到了"),
    "not_included": ("info", "「%s」没勾进接管清单"),
    "ambiguous": ("info", "有几台一样像，反问了一句"),
    "choice_unclear": ("info", "反问之后没听清是哪台，这次没动"),
    "duplicate": ("info", "这句刚被另一台音箱处理过，这台只停嘴"),
    "duplicate_rid": ("info", "同一条记录重复上报，跳过"),
}


def _log_trace(body, prev=None):
    """把 HA 的接管/控制结果写进日志。

    日志原本只到「听到 → 小爱回了什么」，接管发生在 HA 那边，不写进来的话，
    出问题时只能去状态页翻五步链路，翻不了日志。这里记三种有信息量的：
    真动手了、正在等确认、以及值得看一眼的「没接管」原因（反问、实体丢了…）。

    回执会 POST 两次（执行完一次、回查完再一次），所以拿上一个版本比：
    只有出现新进展才写，重复投递不会写两遍。
    """
    if not isinstance(body, dict):
        return
    prev = prev if isinstance(prev, dict) else {}
    query = str(body.get("query") or "").strip()
    tag = "「%s…」" % query[:24] if len(query) > 24 else ("「%s」" % query if query else "")

    act = body.get("action") if isinstance(body.get("action"), dict) else {}
    p_act = prev.get("action") if isinstance(prev.get("action"), dict) else {}
    name = act.get("name") or act.get("entity_id") or ""
    verb = _HA_VERB.get(act.get("verb") or "", act.get("verb") or "")
    svc = ("（%s）" % act["service"]) if act.get("service") else ""
    what = ("%s %s" % (name, verb)).strip()

    def _said():
        h = body.get("hush") if isinstance(body.get("hush"), dict) else {}
        if not h:
            return ""
        if not h.get("ok"):
            return "，没配上音箱，只执行没吭声"
        txt = str(h.get("text") or "").strip()
        return ("，已说「%s」" % (txt[:24] + "…" if len(txt) > 24 else txt)) if txt else ""

    if act and not p_act:
        if act.get("ok") is False:
            poller.log("HA · 没动成%s：%s%s — %s"
                       % (tag, what, svc, body.get("error") or "调用失败"), "error")
        else:
            pwr = "，先开了电源" if act.get("power") else ""
            # 「关闭」时机器本来就没在洗，集成会跳过一次「确定要关闭吗」，
            # 日志里说一声，免得以为是确认那一步坏了
            idle = "，没在洗、没再问" if body.get("idle_off") else ""
            poller.log("HA · 接管%s：%s%s%s%s%s" % (tag, what, svc, pwr, idle, _said()))
    elif body.get("kind") == "confirm" and prev.get("kind") != "confirm":
        h = body.get("hush") if isinstance(body.get("hush"), dict) else {}
        ask = str(h.get("text") or "").strip()
        poller.log("HA · 接管%s：等你确认，问了%s"
                   % (tag, "「%s」" % (ask[:30] + "…" if len(ask) > 30 else ask) if ask else "一句"))

    why = _HA_WHY.get(str(body.get("why") or ""))
    if why and not act and body.get("kind") != "confirm":
        text = why[1] % (body.get("why_name") or "这台设备") if "%s" in why[1] else why[1]
        poller.log("HA · 没有接管%s：%s" % (tag, text), why[0])

    ver = body.get("verify") if isinstance(body.get("verify"), dict) else {}
    p_ver = prev.get("verify") if isinstance(prev.get("verify"), dict) else {}
    if ver and not p_ver and what:
        ok = bool(ver.get("ok"))
        poller.log("HA · %s → %s" % (what, "有反应" if ok else "没响应（回查时间里状态没变）"),
                   "info" if ok else "warn")


def api_version():
    return {
        "version": updater.current(),
        "app_root": updater.APP_ROOT,
        "data_dir": DATA_DIR,
        "docker": updater.in_docker(),
        "update_repo": updater.REPO,
        "last": updater.last_update(),
        # HA 集成那边自报的版本（回执里带的），「关于」页据此提示去 HA 升级
        "integration": trace.agent(),
    }


def api_devices():
    if not (cfg.user_id and cfg.pass_token):
        raise ValueError("还没登录")
    if poller.token is None:
        poller._refresh_token()
    rows = xiaomi.device_list(cfg.user_id, poller.token, cfg.client_id)
    chosen = {d["miot_did"]: d for d in cfg.devices}
    runtime = {r.get("miot_did"): r for r in poller.snapshot().get("devices") or []}
    out = []
    for d in rows:
        did = str(d.get("miotDID") or "")
        cur = chosen.get(did)
        rt = runtime.get(did) or {}
        out.append({"miot_did": did,
                    "mina_id": d.get("deviceID") or "",
                    "hardware": d.get("hardware") or "",
                    "name": d.get("name") or "",
                    "online": d.get("isOnline"),
                    "selected": cur is not None,
                    "ok": rt.get("ok"),
                    "records": rt.get("records", 0),
                    "last_error": rt.get("last_error", "")})
    return {"devices": out}


class Handler(BaseHTTPRequestHandler):
    server_version = "EchoRosetta/" + __version__

    # ---------- 工具 ----------
    def _send(self, code, body, ctype="application/json; charset=utf-8",
              cookie=None, cookie_days=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if cookie is not None:
            # cookie 为空 = 清掉（退出登录）
            age = int((cookie_days or auth.DAYS) * 86400) if cookie else 0
            self.send_header("Set-Cookie",
                             "%s=%s; Path=/; Max-Age=%d; HttpOnly; SameSite=Lax"
                             % (auth.COOKIE, cookie, age))
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    # ---------- 管理密码 ----------
    def _cookie(self, name):
        raw = self.headers.get("Cookie") or ""
        for part in raw.split(";"):
            k, _, v = part.strip().partition("=")
            if k == name:
                return v
        return None

    def _authed(self):
        """没设密码就是全开；设了就看 cookie 对不对（改密码后旧 cookie 自动失效）。"""
        if not cfg.auth_enabled:
            return True
        return auth.check(self._cookie(auth.COOKIE), cfg.auth_secret(), cfg.auth_hash)

    def _deny(self):
        return self._send(401, {"error": "需要管理密码", "auth": True})

    def _json_body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return {}

    def log_message(self, fmt, *args):   # 静音默认访问日志
        return

    def _from_lan(self):
        """升级会替换程序代码，只允许内网/本机发起，避免页面被暴露后被人利用。"""
        try:
            ip = ipaddress.ip_address(self.client_address[0])
        except Exception:
            return False
        return ip.is_private or ip.is_loopback

    # ---------- 静态 ----------
    def _static(self, path):
        if path in ("/", ""):
            name = "index.html"
        else:
            name = path.lstrip("/")
            if name.startswith("static/"):
                name = name[len("static/"):]
        full = os.path.normpath(os.path.join(STATIC, name))
        if not full.startswith(STATIC) or not os.path.isfile(full):
            return self._send(404, {"error": "not found"})
        ext = os.path.splitext(full)[1].lower()
        with open(full, "rb") as f:
            self._send(200, f.read(), MIME.get(ext, "application/octet-stream"))

    # ---------- 路由 ----------
    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        p = u.path
        try:
            if p == "/healthz":
                return self._send(200, {"ok": True})
            if p.startswith("/api/"):
                return self._api_get(p, urllib.parse.parse_qs(u.query))
            return self._static(p)
        except Exception as exc:
            return self._send(500, {"error": str(exc)})

    def _api_get(self, p, q):
        if p == "/api/auth/state":
            return self._send(200, {"enabled": cfg.auth_enabled,
                                    "authed": self._authed(),
                                    "days": auth.DAYS})
        if p != "/api/trace" and p not in AUTH_OPEN and not self._authed():
            return self._deny()
        if p == "/api/status":
            return self._send(200, api_status())
        if p == "/api/version":
            return self._send(200, api_version())
        if p == "/api/update/progress":
            return self._send(200, updater.progress())
        if p == "/api/devices":
            return self._send(200, api_devices())
        if p == "/api/login/qr.png":
            try:
                img = qr.png()
            except Exception as exc:
                return self._send(500, {"error": str(exc)})
            if not img:
                return self._send(404, {"error": "还没有二维码，请先生成"})
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(img)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                self.wfile.write(img)
            except Exception:
                pass
            return None
        if p == "/api/logs":
            n = int((q.get("n") or ["80"])[0])
            return self._send(200, {"logs": poller.tail(n)})
        if p == "/api/config":
            return self._send(200, cfg.masked())
        if p == "/healthz":
            return self._send(200, {"ok": True})
        return self._send(404, {"error": "未知接口"})

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        p = u.path
        body = self._json_body()
        try:
            if p == "/api/trace":
                # HA 集成执行完回调过来：不落盘，只留最近几十条给界面画链路。
                # 只收内网来源，避免页面被暴露到公网后谁都能塞一条假回执。
                if not self._from_lan():
                    return self._send(403, {"error": "只接受内网来源"})
                rid = str(body.get("rid") or "")
                prev = trace.get(rid)          # 先取旧的，才知道这条是不是新进展
                if not trace.put(body):
                    return self._send(400, {"error": "缺少 rid"})
                _log_trace(body, prev)
                return self._send(200, {"ok": True})
            if p == "/api/auth/login":
                code, out = auth_login(body.get("password") or "",
                                       self.client_address[0])
                cookie = out.pop("cookie", None) if code == 200 else None
                return self._send(code, out, cookie=cookie)
            if p == "/api/auth/logout":
                return self._send(200, {"ok": True}, cookie="")
            if p == "/api/auth/password":
                # 没设过密码时谁都能设第一个；设过之后必须带对旧密码（在 auth_password 里校验）
                code, out = auth_password(body.get("old") or "", body.get("new") or "",
                                          self.client_address[0])
                cookie = out.pop("cookie", None) if code == 200 and out.get("enabled") else None
                return self._send(code, out, cookie=cookie)
            if not self._authed():
                return self._deny()
            if p == "/api/login/qr":
                return self._send(200, qr.start())
            if p == "/api/logout":
                cfg.clear_user()
                poller.stop()
                poller.log("已退出登录")
                return self._send(200, {"ok": True})
            if p == "/api/devices":
                rows = body.get("devices")
                if not isinstance(rows, list):
                    return self._send(400, {"error": "devices 需要是列表"})
                # 已经解析到的 mina_id / hardware 要留着，别因为重选一次就重新解析
                old = {d["miot_did"]: d for d in cfg.devices}
                merged = []
                for row in rows:
                    did = str((row or {}).get("miot_did") or "")
                    if not did:
                        continue
                    merged.append({**old.get(did, {}), **(row or {})})
                saved = cfg.set_devices(merged)
                poller.log("已选择 %d 台音箱" % len(saved))
                return self._send(200, {"ok": True, "devices": saved})
            if p == "/api/device":
                # 0.3.x 的单选接口，留着让旧脚本还能用；新前端走 /api/devices
                did = str(body.get("miot_did") or "")
                if not did:
                    return self._send(400, {"error": "缺少 miot_did"})
                cfg.set_devices([{"miot_did": did, "name": body.get("name") or ""}])
                return self._send(200, {"ok": True})
            if p == "/api/config":
                patch = {}
                if "poller" in body:
                    pl = body["poller"] or {}
                    patch["poller"] = {}
                    if "interval" in pl:
                        patch["poller"]["interval"] = max(1.0, float(pl["interval"]))
                    if "limit" in pl:
                        patch["poller"]["limit"] = max(1, min(50, int(pl["limit"])))
                if "sinks" in body:
                    patch["sinks"] = body["sinks"]
                cfg.patch(patch)
                return self._send(200, cfg.masked())
            if p == "/api/poller":
                action = body.get("action")
                if action == "start":
                    cfg.patch({"poller": {"running": True}})
                    poller.start()
                elif action == "stop":
                    cfg.patch({"poller": {"running": False}})
                    poller.stop()
                return self._send(200, poller.snapshot())
            if p == "/api/update/check":
                return self._send(200, updater.check())
            if p == "/api/update/apply":
                if not self._from_lan():
                    return self._send(403, {"error": "只允许从内网升级"})
                m = {"version": body.get("version") or "",
                     "url": body.get("url") or "",
                     "sha256": body.get("sha256") or "",
                     "sha_file": body.get("sha_file") or "",
                     "source": body.get("source") or ""}
                if not m["url"]:
                    raise ValueError("缺少下载地址，请先点「检查更新」")
                info = updater.apply(m)
                poller.log("已升级 %s → %s，重启中" % (info["from"], info["to"]))
                return self._send(200, dict(ok=True, restart=updater.restart(), **info))
            if p == "/api/update/rollback":
                if not self._from_lan():
                    return self._send(403, {"error": "只允许从内网升级"})
                info = updater.rollback()
                poller.log("已回滚到 %s，重启中" % info["to"])
                return self._send(200, dict(ok=True, restart=updater.restart(), **info))
            if p == "/api/test-push":
                # query 可自定义：既能测连通，也能真跑一遍下游逻辑
                q = (body.get("query") or "测试推送").strip()
                sample = {"t": time.strftime("%Y-%m-%dT%H:%M:%S"),
                          "query": q, "answer": body.get("answer", "来自 EchoRosetta"),
                          "rid": "test-%.0f" % time.time()}
                devs = cfg.devices
                if devs:      # 带上音箱信息，顺便能测 HA 侧的匹配
                    sample["device"] = {k: devs[0][k] for k in
                                        ("name", "miot_did", "mina_id", "hardware")}
                try:
                    poller.push(sample, body.get("webhook") or None)
                except Exception as exc:
                    return self._send(400, {"error": str(exc)})
                return self._send(200, {"ok": True})
            return self._send(404, {"error": "未知接口"})
        except Exception as exc:
            return self._send(500, {"error": str(exc)})

    # 设备列表要等 token，给前端一个同步端点
    def do_PUT(self):
        return self._send(405, {"error": "method not allowed"})


def main():
    poller.log("EchoRosetta %s 启动，数据目录 %s" % (__version__, DATA_DIR))
    if cfg.get("user", "client_id"):
        poller.log("检测到已登录账号 %s" % cfg.user_id)
    if cfg.get("poller", "running", default=True):
        poller.start()
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print("listening on :%d" % PORT, flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
