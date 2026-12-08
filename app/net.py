"""采集器自己的地址 —— 随 webhook 一起报给 HA。

HA 那边要回执（`POST /api/trace`）就得知道采集器在哪。原先只能看 webhook 请求的
来源 IP，端口靠猜（19991 / 8080），换个端口、挂个反代、或者容器网络一变就断，
还得人工去集成设置里填「采集器地址」。

现在改成**自报家门**：每次推 webhook 时带一个 `_collector` 字段，写明自己的端口和
能想到的地址，HA 直接拿来用。不是「猜得更准」，是根本不用猜。
"""

import os
import socket
import urllib.parse

# 监听端口：容器里是 8080，宿主机映射成 19991（见 docker-compose 的 ports）
PORT = int(os.environ.get("PORT") or 8080)

# 可选：采集器对外的地址，例如 http://192.168.1.10:19991
# 只有「自己算出来的地址 HA 都够不着」（反代、跨网段、容器网络特殊）时才需要填。
PUBLIC_URL = (os.environ.get("PUBLIC_URL") or "").strip()

MAX_URLS = 4


def _clean(url):
    """只留「协议 + 主机 + 端口」，去掉路径尾斜杠；不是 http(s) 就丢掉。"""
    u = str(url or "").strip()
    if not u:
        return ""
    if "://" not in u:
        u = "http://" + u
    try:
        p = urllib.parse.urlsplit(u)
    except ValueError:
        return ""
    if p.scheme not in ("http", "https") or not p.hostname:
        return ""
    if p.username or p.password:        # 地址里不该带账号密码
        return ""
    netloc = p.hostname if not p.port else "%s:%d" % (p.hostname, p.port)
    return "%s://%s" % (p.scheme, netloc)


def _outbound_ip(host):
    """到 webhook 那台机器的本地出口地址。

    UDP connect 不发任何包，只是让内核把路由选出来 —— 比自己枚举网卡准，
    容器里拿到的就是容器地址（HA 常常就在同一个 bridge 上，正好能用）。
    """
    if not host:
        return ""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect((host, 80))
            return s.getsockname()[0]
        finally:
            s.close()
    except OSError:
        return ""


def _local_ips():
    """本机所有 IPv4 地址（拿不到就空着，不影响主流程）。

    局域网地址排前面，回环放最后：同机部署时 127.0.0.1 也能用，但它对别的机器没意义。
    """
    out = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip not in out:
                out.append(ip)
    except OSError:
        pass
    return ([ip for ip in out if not ip.startswith("127.")] +
            [ip for ip in out if ip.startswith("127.")])


def collector_meta(webhook_url=""):
    """丢进 webhook 请求体的 `_collector`：让 HA 不用猜。"""
    host = ""
    try:
        host = urllib.parse.urlsplit(str(webhook_url or "")).hostname or ""
    except ValueError:
        host = ""

    urls = []
    for u in [PUBLIC_URL]:
        if u:
            urls.append(u)
    for ip in [_outbound_ip(host)] + _local_ips():
        if ip:
            urls.append("http://%s:%d" % (ip, PORT))

    seen, keep = set(), []
    for u in urls:
        c = _clean(u)
        if c and c not in seen:
            seen.add(c)
            keep.append(c)
    return {"port": PORT, "urls": keep[:MAX_URLS]}
