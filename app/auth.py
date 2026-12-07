"""管理密码：网页和接口的进门钥匙。

默认不设密码，和以前一样随便打开；一旦设了，除了下面这几条，所有 `/api/`
都要先登录：

* `/api/trace` —— HA 集成执行完要回调进来，它没有密码
* `/api/auth/state`、`/api/auth/login`、`/api/auth/logout` —— 登录本身
* `/healthz` —— docker 的健康检查

密码不存明文：PBKDF2-HMAC-SHA256 + 16 字节随机 salt，存在 data/config.json（600）。
登录态不用会话表：cookie 里放 `v1.<过期时间>.<签名>`，签名密钥由
`随机 secret + 密码哈希` 推出来 —— 所以改密码之后，旧浏览器上的 cookie 自动失效，
进程重启也不用重新登录（secret 存在 config 里）。
"""

import hashlib
import hmac
import secrets
import threading
import time

COOKIE = "er_admin"     # 别用太普通的名字，免得和别的服务撞
ITER = 200_000          # 树莓派上也只要 0.1 秒左右，够用了
DAYS = 30               # cookie 有效期
FAIL_MAX = 5            # 连续输错几次
FAIL_WAIT = 60          # 就歇多久（秒），挡一下暴力猜

_lock = threading.Lock()
_fails = {}             # ip -> [失败次数, 解锁时间]


# ---------------- 密码 ----------------
def hash_password(password):
    """→ `pbkdf2$次数$salt$hash`，全部十六进制，能直接存 json。"""
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, ITER)
    return "pbkdf2$%d$%s$%s" % (ITER, salt.hex(), dk.hex())


def verify(password, stored):
    """密码对不对。stored 坏了、为空、格式不对，一律当错。"""
    if not password or not stored:
        return False
    try:
        algo, rounds, salt, want = str(stored).split("$")
        if algo != "pbkdf2":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                                 bytes.fromhex(salt), int(rounds))
    except Exception:
        return False
    return hmac.compare_digest(dk.hex(), want)


# ---------------- 登录态 ----------------
def _key(secret, password_hash):
    """签名密钥：secret 保证跨重启不变，password_hash 保证改密码即失效。"""
    return hashlib.sha256(("%s|%s" % (secret, password_hash)).encode("utf-8")).digest()


def issue(secret, password_hash, days=None):
    """发一张 cookie。"""
    exp = int(time.time()) + (days or DAYS) * 86400
    msg = "v1.%d" % exp
    sig = hmac.new(_key(secret, password_hash), msg.encode("utf-8"),
                   hashlib.sha256).hexdigest()[:40]
    return "%s.%s" % (msg, sig)


def check(token, secret, password_hash):
    """这张 cookie 还能用吗。"""
    if not token or not secret or not password_hash:
        return False
    try:
        ver, exp_s, sig = str(token).split(".")
        if ver != "v1" or int(exp_s) < time.time():
            return False
    except Exception:
        return False
    want = hmac.new(_key(secret, password_hash), ("v1.%s" % exp_s).encode("utf-8"),
                    hashlib.sha256).hexdigest()[:40]
    return hmac.compare_digest(sig, want)


# ---------------- 猜密码限速 ----------------
def wait_left(ip):
    """这个 IP 还要等几秒才能再试（0 表示可以试）。"""
    now = time.time()
    with _lock:
        row = _fails.get(str(ip))
        if not row:
            return 0
        until = row[1]
        if until > now:
            return int(until - now + 0.999)
        if until:
            # 锁定已经过期：清掉，重新开始数（注意别把「还没锁」的计数也清了，
            # 那样连续输错永远攒不到 5 次）
            _fails.pop(str(ip), None)
        return 0


def record_fail(ip):
    """记一次输错。返回还剩几次机会（0 表示刚被锁上）。"""
    now = time.time()
    with _lock:
        row = _fails.setdefault(str(ip), [0, 0])
        if row[1] > now:                 # 正在锁着，再输错就续锁
            row[1] = now + FAIL_WAIT
            return 0
        row[0] += 1
        if row[0] >= FAIL_MAX:
            row[0] = 0
            row[1] = now + FAIL_WAIT
            return 0
        return FAIL_MAX - row[0]


def clear_fail(ip):
    with _lock:
        _fails.pop(str(ip), None)
