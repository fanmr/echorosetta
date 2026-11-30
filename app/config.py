"""配置持久化：data/config.json（0600）。"""

import copy
import json
import os
import threading

DATA_DIR = os.environ.get("DATA_DIR") or os.path.join(os.getcwd(), "data")
CONFIG_PATH = os.path.join(DATA_DIR, "config.json")

DEFAULTS = {
    "user": {"user_id": "", "pass_token": "", "client_id": "", "logged_in_at": 0},
    "device": {"miot_did": "", "mina_id": "", "hardware": "", "name": ""},
    "poller": {"interval": 1.5, "limit": 10, "running": True},
    "sinks": {
        "jsonl": {"enabled": True},
        "webhook": {"enabled": False, "url": "", "timeout": 8},
    },
}


def _merge(base, patch):
    out = copy.deepcopy(base)
    for k, v in (patch or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


class Config:
    def __init__(self, path=CONFIG_PATH):
        self.path = path
        self._lock = threading.RLock()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.data = self._load()

    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                return _merge(DEFAULTS, json.load(f))
        except Exception:
            return copy.deepcopy(DEFAULTS)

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
        return d

    # ---- 便捷 ----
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
