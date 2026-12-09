"""配置持久化：data/config.json（0600）。"""

import copy
import json
import os
import threading

DATA_DIR = os.environ.get("DATA_DIR") or os.path.join(os.getcwd(), "data")
CONFIG_PATH = os.path.join(DATA_DIR, "config.json")

DEVICE_KEYS = ("miot_did", "mina_id", "hardware", "name")

DEFAULTS = {
    "user": {"user_id": "", "pass_token": "", "client_id": "", "logged_in_at": 0},
    # 选中的音箱（可以多台）。列表里有谁就采集谁，顺序即界面顺序
    "devices": [],
    # 0.3.x 的单台配置。新代码不再写它，只为「降级回 0.3.x 时还能继续跑」留着，
    # 首次启动会把它迁进 devices，之后两边不再同步
    "device": {"miot_did": "", "mina_id": "", "hardware": "", "name": ""},
    "poller": {"interval": 1.0, "limit": 10, "running": True},
    "sinks": {
        "jsonl": {"enabled": True},
        "webhook": {"enabled": False, "url": "", "timeout": 8},
    },
    # 管理密码：默认关闭。hash 为空表示没设过；secret 用来签登录 cookie，
    # 只在第一次设置密码时随机生成，别手改（改了所有人都要重新登录）
    "auth": {"enabled": False, "hash": "", "secret": ""},
}


def _merge(base, patch):
    out = copy.deepcopy(base)
    for k, v in (patch or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def clean_device(row):
    """只留认识的字段，且全部转成字符串（前端/接口传进来的可能是数字）。"""
    row = row or {}
    return {k: str(row.get(k) or "") for k in DEVICE_KEYS}


class Config:
    def __init__(self, path=CONFIG_PATH):
        self.path = path
        self._lock = threading.RLock()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.data = self._load()
        if self._migrate():
            self.save()

    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                return _merge(DEFAULTS, json.load(f))
        except Exception:
            return copy.deepcopy(DEFAULTS)

    def _migrate(self):
        """0.3.x 的 device（单台）→ devices（列表）。返回是否需要落盘。

        只在 devices 为空时迁一次：老字段原样保留，万一降级回 0.3.x，
        它读到 device 仍然是原来那台，不会变成「还没选择音箱」。
        """
        if self.get("devices"):
            return False
        old = clean_device(self.get("device"))
        if not old["miot_did"]:
            return False
        self.data["devices"] = [old]
        return True

    def save(self):
        with self._lock:
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.data, f, ensure_ascii=False, indent=2)
            try:
                os.chmod(tmp, 0o600)
            except Exception:
                pass
            os.replace(tmp, self.path)

    def get(self, *keys, default=None):
        with self._lock:
            cur = self.data
            for k in keys:
                if not isinstance(cur, dict) or k not in cur:
                    return default
                cur = cur[k]
            return cur

    def patch(self, changes):
        with self._lock:
            self.data = _merge(self.data, changes)
            self.save()
            return self.data

    def masked(self):
        """给前端用：密码/token 只显示是否已设置。"""
        with self._lock:
            d = copy.deepcopy(self.data)
        u = d.get("user") or {}
        u["has_token"] = bool(u.get("pass_token"))
        u["pass_token"] = "******" if u.get("pass_token") else ""
        d["user"] = u
        # 管理密码：只给「设没设」，哈希和签名密钥一律不出门
        a = d.get("auth") or {}
        d["auth"] = {"enabled": bool(a.get("enabled") and a.get("hash")),
                     "has_password": bool(a.get("hash"))}
        return d

    # ---- 管理密码 ----
    @property
    def auth_hash(self):
        return str(self.get("auth", "hash", default="") or "")

    @property
    def auth_enabled(self):
        """设了密码且开关打开才算启用。只填了 hash 但关着的，等同没设。"""
        return bool(self.get("auth", "enabled", default=False)) and bool(self.auth_hash)

    def auth_secret(self):
        """签名密钥，没有就现生成一个存下（0600 的 config，跟 passToken 同级别）。"""
        cur = str(self.get("auth", "secret", default="") or "")
        if cur:
            return cur
        secret = __import__("secrets").token_hex(32)
        self.patch({"auth": {"secret": secret}})
        return secret

    def set_auth(self, password_hash, enabled=True):
        """设置/修改/关闭密码。关闭时清掉 hash，secret 留着（下次接着用）。"""
        if not enabled:
            self.patch({"auth": {"enabled": False, "hash": ""}})
            return False
        if not password_hash:
            raise ValueError("密码哈希为空")
        self.patch({"auth": {"enabled": True, "hash": password_hash}})
        return True

    # ---- 便捷 ----
    @property
    def devices(self):
        """选中的音箱列表（已清洗、已去重）。"""
        out, seen = [], set()
        for row in (self.get("devices", default=[]) or []):
            d = clean_device(row)
            if not d["miot_did"] or d["miot_did"] in seen:
                continue
            seen.add(d["miot_did"])
            out.append(d)
        return out

    def set_devices(self, rows):
        """整体替换选中列表。mina_id / hardware 由 poller 解析后回写。"""
        out, seen = [], set()
        for row in (rows or []):
            d = clean_device(row)
            if not d["miot_did"] or d["miot_did"] in seen:
                continue
            seen.add(d["miot_did"])
            out.append(d)
        self.patch({"devices": out})
        return out

    @property
    def user_id(self):
        return self.get("user", "user_id", default="")

    @property
    def pass_token(self):
        return self.get("user", "pass_token", default="")

    @property
    def client_id(self):
        return self.get("user", "client_id", default="")

    def set_user(self, user_id, pass_token, client_id):
        self.patch({"user": {"user_id": str(user_id), "pass_token": pass_token,
                             "client_id": client_id, "logged_in_at": int(__import__("time").time())}})

    def clear_user(self):
        self.patch({"user": {"user_id": "", "pass_token": "", "logged_in_at": 0}})
