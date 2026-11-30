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
import hashlib
import http.cookiejar
import json
import time
import urllib.parse
import urllib.request
import uuid

PREFIX = "&&&START&&&"
SID = "micoapi"
ACCOUNT = "https://account.xiaomi.com"
MINA_API = "https://api2.mina.mi.com"
PROFILE = "https://userprofile.mina.mi.com"


class XiaomiError(Exception):
    pass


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


def _get(url, client_id, timeout=30, headers=None):
    req = urllib.request.Request(url)
    req.add_header("User-Agent", user_agent(client_id))
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read(), resp.headers


def qr_start(client_id):
    """申请一个登录二维码。返回 {qr, lp, timeout, expires_at}。"""
    q = urllib.parse.urlencode({"_json": "true", "sid": SID, "locale": "zh_CN"})
    body, _ = _get(ACCOUNT + "/longPolling/loginUrl?" + q, client_id)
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
        body, _ = _get(lp, client_id, timeout=wait)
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
    body, headers = _get(url, client_id, timeout=30, headers={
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
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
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
    body, _ = _get(MINA_API + "/admin/v2/device_list?" + q, client_id, timeout=25,
                   headers={"Cookie": "userId=%s; serviceToken=%s; channel=MI_APP_STORE"
                                      % (user_id, service_token)})
    d = _decode(body)
    if d.get("code") not in (0, None):
        raise XiaomiError("设备列表失败: %s" % (d.get("message") or d.get("code")))
    return d.get("data") or []


def conversations(user_id, service_token, client_id, mina_device_id,
                  hardware, limit=10):
    q = urllib.parse.urlencode({
        "source": "dialogu", "hardware": hardware,
        "timestamp": int(time.time() * 1000), "limit": str(limit)})
    body, _ = _get(PROFILE + "/device_profile/v2/conversation?" + q, client_id,
                   timeout=25,
                   headers={"Cookie": "userId=%s; serviceToken=%s; deviceId=%s"
                                      % (user_id, service_token, mina_device_id)})
    d = _decode(body)
    inner = json.loads(d.get("data") or "{}")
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
