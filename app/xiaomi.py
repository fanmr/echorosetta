"""小米账号与 Mina（小爱）接口封装 —— 只用标准库。

登录链路：
    二维码(longPolling/loginUrl) → 用户扫码确认 → passToken  (+ userId / ssecurity / nonce)
    passToken → serviceLogin(sid=micoapi) + clientSign → serviceToken（短期，几小时）
    serviceToken → device_list / conversation（拉对话记录）

已知坑（都踩过）：
  · hardware 要传 L17A 这种型号，不是 xiaomi.wifispeaker.l17a，否则 code=999
  · 拉对话的 deviceId 要用 Mina deviceID（device_list 里的 deviceID），不是 miotDID，
    传错会返回 code=0 但 records 为空 —— 看起来像"没有对话"
  · UA 里的 client id 必须与登录时的 deviceId 一致
"""

import base64
import errno
import hashlib
import http.client
import http.cookiejar
import json
import random
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

PREFIX = "&&&START&&&"
SID = "micoapi"
ACCOUNT = "https://account.xiaomi.com"
MINA_API = "https://api2.mina.mi.com"
PROFILE = "https://userprofile.mina.mi.com"

# 拉记录的接口正常 30 毫秒就回来，10 秒还没动静基本是卡死了。
# 超时给得越长，「一轮」被拖住的时间就越长（1.5 秒的节奏等 25 秒毫无意义）。
DEFAULT_TIMEOUT = 10
RETRY_TRIES = 3                 # 瞬时错误总共试几次
RETRY_DELAYS = (0.35, 0.9)      # 每次重试前等多久（再加一点随机抖动）

# 这些 errno 属于「再试一次大概率就好了」：DNS 暂时不可用、路由/网卡抖、
# 对端重置连接。业务错误（code != 0）不走这里 —— 重试一百次也是那个结果。
_RETRY_ERRNOS = {
    errno.EAGAIN, errno.ETIMEDOUT, errno.ENETUNREACH, errno.EHOSTUNREACH,
    errno.ECONNRESET, errno.ECONNREFUSED, errno.EPIPE, errno.ENETDOWN,
}


class XiaomiError(Exception):
    pass


class _V4Connection(http.client.HTTPSConnection):
    """只走 IPv4 的 HTTPS 连接。

    容器里一般没有 IPv6 路由，而小米的 DNS 会把 AAAA 一起返回（实测
    userprofile.mina.mi.com 是 v4,v4,v6,v6，v6 那条必然 ENETUNREACH）。
    标准库会逐个试，v6 那次纯属白撞；更麻烦的是 v4 偶发超时后，最后抛出
    来的是 v6 的 ENETUNREACH —— 日志看着像「网络不可达」，实际是 v4 慢。
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # HTTPConnection.__init__ 把 _create_connection 设成了实例属性，
        # 子类的同名方法会被它盖掉，所以这里显式换回自己的
        self._create_connection = self._connect_v4

    def _connect_v4(self, address, timeout=None, source_address=None):
        host, port = address
        infos = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
        v4 = [i for i in infos if i[0] == socket.AF_INET]
        last = None
        for af, socktype, proto, _canon, sa in (v4 or infos):
            sock = None
            try:
                sock = socket.socket(af, socktype, proto)
                if timeout is not None:
                    sock.settimeout(timeout)
                if source_address:
                    sock.bind(source_address)
                sock.connect(sa)
                return sock
            except OSError as exc:
                last = exc
                if sock is not None:
                    sock.close()
        if last is not None:
            raise last
        raise OSError("解析不到可用地址：%s" % host)


class _V4Handler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_V4Connection, req, context=self._context)


def _build_opener(*handlers):
    return urllib.request.build_opener(_V4Handler(), *handlers)


_OPENER = None


def _opener():
    """共用一个 opener：它本身无状态，但每次新建都要重新装一遍 handler。"""
    global _OPENER
    if _OPENER is None:
        _OPENER = _build_opener()
    return _OPENER


def _is_timeout(exc):
    if isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, BaseException):
        exc = exc.reason
    return isinstance(exc, (TimeoutError, socket.timeout))


def retryable(exc):
    """这个异常值得再试一次吗？"""
    if isinstance(exc, urllib.error.HTTPError):
        # 5xx / 429 是对方临时扛不住；4xx 是我们自己请求有问题，重试没意义
        return exc.code >= 500 or exc.code == 429
    if isinstance(exc, urllib.error.URLError):
        if isinstance(exc.reason, BaseException):
            exc = exc.reason
        else:
            return False
    if isinstance(exc, ssl.SSLError):
        # 弱证书（EE certificate key too weak）是某个节点的问题，换一个 IP 可能就好
        return True
    if isinstance(exc, socket.gaierror):
        return True
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return True
    if isinstance(exc, OSError):
        return exc.errno in _RETRY_ERRNOS
    return isinstance(exc, http.client.HTTPException)


def new_client_id():
    return uuid.uuid4().hex[:32]


def user_agent(client_id):
    return ("Android-7.1.1-1.0.0-ONEPLUS A3010-136-%s APP/xiaomi.smarthome APPV/62830"
            % client_id)


def _decode(body):
    s = body.decode("utf-8", "replace") if isinstance(body, bytes) else body
    if s.startswith(PREFIX):
        s = s[len(PREFIX):]
    return json.loads(s)


def _get(url, client_id, timeout=DEFAULT_TIMEOUT, headers=None,
         tries=RETRY_TRIES, on_retry=None):
    """GET 一个接口，瞬时失败自己重试。

    轮询是每台 1.5 秒一次的长跑，一天几万次请求，DNS/路由偶尔抖一下是常态。
    以前一次抖动就记一条红字错误、这轮直接放弃，看着像服务坏了；现在先重试
    （0.35s / 0.9s，带抖动），重试成功就当没发生 —— 只有连续失败才往上抛。

    tries 可以调小：二维码长轮询「读超时＝还没人扫」，那是正常状态，不能重试。
    """
    req = urllib.request.Request(url)
    req.add_header("User-Agent", user_agent(client_id))
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    tries = max(1, int(tries))
    last = None
    for i in range(tries):
        try:
            with _opener().open(req, timeout=timeout) as resp:
                return resp.read(), resp.headers
        except Exception as exc:
            last = exc
            # 超时说明对端真慢/真卡，只再给一次机会：多试只会把这一轮拖得更长
            budget = min(tries, 2) if _is_timeout(exc) else tries
            if i + 1 >= budget or not retryable(exc):
                raise
            delay = RETRY_DELAYS[min(i, len(RETRY_DELAYS) - 1)]
            if on_retry is not None:
                try:
                    on_retry(exc, i + 1, delay)
                except Exception:
                    pass
            time.sleep(delay + random.uniform(0, 0.12))
    raise last


def qr_start(client_id):
    """申请一个登录二维码。返回 {qr, lp, timeout, expires_at}。"""
    q = urllib.parse.urlencode({"_json": "true", "sid": SID, "locale": "zh_CN"})
    body, _ = _get(ACCOUNT + "/longPolling/loginUrl?" + q, client_id, timeout=30)
    d = _decode(body)
    if d.get("code") != 0 or not d.get("qr"):
        raise XiaomiError("二维码申请失败: %s" % (d.get("description") or d))
    timeout = int(d.get("timeout") or 300)
    return {"qr": d["qr"], "lp": d["lp"], "timeout": timeout,
            "expires_at": time.time() + timeout}


def qr_image(qr_url, client_id):
    """二维码是小米直接给的 PNG，取回来给前端显示（别自己再编码一层）。"""
    body, headers = _get(qr_url, client_id, timeout=25)
    if not body.startswith(b"\x89PNG"):
        raise XiaomiError("二维码不是 PNG：%s" % (headers.get("Content-Type") or "")[:40])
    return body


def qr_poll(lp, client_id, wait=30):
    """长轮询一次。未扫码时服务端会挂起到 wait 秒。

    返回 (state, data)：
        ("waiting", None)              还没扫
        ("done", {...passToken...})     已确认
        ("expired", None)              二维码过期
    """
    try:
        # 读超时就是「还没人扫」，不是错误：不重试，否则一次等待会翻倍
        body, _ = _get(lp, client_id, timeout=wait, tries=1)
    except Exception as exc:
        # 读超时＝还没人扫，属于正常
        if "timed out" in str(exc).lower():
            return "waiting", None
        raise
    try:
        d = _decode(body)
    except Exception:
        return "waiting", None
    if d.get("passToken"):
        return "done", d
    code = d.get("code")
    if code in (0, None) and d.get("location"):
        return "done", d
    if code in (700, 70001, 70002):
        return "waiting", None
    if code:
        return "waiting", {"error": d.get("description") or str(code)}
    return "waiting", None


def service_login(user_id, pass_token, client_id):
    """用 passToken 换 serviceToken（同时可能续期 passToken）。"""
    url = ACCOUNT + "/pass/serviceLogin?" + urllib.parse.urlencode(
        {"sid": SID, "_json": "true"})
    body, headers = _get(url, client_id, timeout=15, headers={
        "Cookie": "passToken=%s; userId=%s; deviceId=%s; sdkVersion=3.8.6"
                  % (pass_token, user_id, client_id)})
    d = _decode(body)
    if d.get("code") not in (0, None):
        raise XiaomiError("登录态失效（code=%s %s）"
                          % (d.get("code"), d.get("description") or ""))
    return _follow_login(d, client_id)


def _follow_login(d, client_id):
    loc = d.get("location")
    if not loc:
        raise XiaomiError("登录响应缺少 location")
    ssec = d.get("ssecurity") or ""
    nonce = d.get("nonce") or ""
    sign = base64.b64encode(
        hashlib.sha1(("nonce=%s&%s" % (nonce, ssec)).encode()).digest()).decode()
    sep = "&" if "?" in loc else "?"
    nxt = loc + sep + "_userIdNeedEncrypt=true&clientSign=" + urllib.parse.quote(sign)

    jar = http.cookiejar.CookieJar()
    opener = _build_opener(urllib.request.HTTPCookieProcessor(jar))
    req = urllib.request.Request(nxt)
    req.add_header("User-Agent", user_agent(client_id))
    opener.open(req, timeout=30).read()

    token = None
    for ck in jar:
        if ck.name == "serviceToken" and ck.value not in ("", "EXPIRED"):
            token = ck.value
    if not token:
        raise XiaomiError("没拿到 serviceToken（可能需要在手机上确认登录）")
    return {"service_token": token, "user_id": d.get("userId"),
            "pass_token": d.get("passToken")}


def finish_qr(d, client_id):
    """扫码确认后的收尾：跟随 location 换 serviceToken。"""
    out = _follow_login(d, client_id)
    out["user_id"] = out.get("user_id") or d.get("userId")
    out["pass_token"] = out.get("pass_token") or d.get("passToken")
    if not out.get("pass_token"):
        raise XiaomiError("扫码结果里没有 passToken")
    return out


def device_list(user_id, service_token, client_id):
    q = urllib.parse.urlencode({"requestId": "app_android_" + client_id[:24]})
    body, _ = _get(MINA_API + "/admin/v2/device_list?" + q, client_id, timeout=15,
                   headers={"Cookie": "userId=%s; serviceToken=%s; channel=MI_APP_STORE"
                                      % (user_id, service_token)})
    d = _decode(body)
    if d.get("code") not in (0, None):
        raise XiaomiError("设备列表失败: %s" % (d.get("message") or d.get("code")))
    return d.get("data") or []


def conversations(user_id, service_token, client_id, mina_device_id,
                  hardware, limit=10, on_retry=None):
    q = urllib.parse.urlencode({
        "source": "dialogu", "hardware": hardware,
        "timestamp": int(time.time() * 1000), "limit": str(limit)})
    body, _ = _get(PROFILE + "/device_profile/v2/conversation?" + q, client_id,
                   timeout=DEFAULT_TIMEOUT, on_retry=on_retry,
                   headers={"Cookie": "userId=%s; serviceToken=%s; deviceId=%s"
                                      % (user_id, service_token, mina_device_id)})
    try:
        d = _decode(body)
    except ValueError:
        raise XiaomiError("拉对话返回的不是 JSON：%s" % body[:60])
    # 以前不查 code：token 失效时接口回一个没有 data 的 JSON，这里会当成
    # 「这段时间没人说话」—— 采集看着一切正常，实际早就停了
    code = d.get("code")
    if code not in (0, None):
        msg = d.get("message") or d.get("description") or ""
        raise XiaomiError("拉对话失败（code=%s%s）" % (code, (" " + msg) if msg else ""))
    try:
        inner = json.loads(d.get("data") or "{}")
    except ValueError:
        raise XiaomiError("对话记录不是 JSON：%s" % str(d.get("data"))[:60])
    return inner.get("records") or []


def normalize(rec, device=None):
    """把一条原始记录压成 {t, query, answer, rid, device}。

    device 只有多音箱采集时才有值：下游靠它判断这句话是哪台音箱听到的
    （决定在哪台音箱上打断、补句）。
    """
    answer = ""
    for a in (rec.get("answers") or []):
        text = (a.get("tts") or {}).get("text")
        if text:
            answer = text
            break
    ts = (rec.get("time") or 0) / 1000
    item = {
        "t": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(ts)) if ts else "",
        "query": (rec.get("query") or "").strip(),
        "answer": answer,
        "rid": rec.get("requestId") or "",
    }
    if device:
        item["device"] = {
            "name": device.get("name") or "",
            "miot_did": str(device.get("miot_did") or ""),
            "mina_id": device.get("mina_id") or "",
            "hardware": device.get("hardware") or "",
        }
    return item
