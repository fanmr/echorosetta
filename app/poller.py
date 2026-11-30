"""采集循环：轮询小爱对话记录 → 去重 → 落盘 / 推送。"""

import collections
import json
import os
import threading
import time
import urllib.request

from . import xiaomi
from .config import DATA_DIR

REFRESH = 4 * 3600          # serviceToken 4 小时换一次
MAX_KNOWN = 5000            # 去重集合上限


class Poller:
    def __init__(self, cfg):
        self.cfg = cfg
        self._stop = threading.Event()
        self._thread = None
        self._lock = threading.RLock()
        self.logs = collections.deque(maxlen=400)
        self.token = None
        self.token_at = 0
        self.state = {
            "running": False,
            "last_ok": 0,
            "last_error": "",
            "records": 0,
            "pushed": 0,
            "today": 0,
            "last_record": None,
        }
        self._known = set()
        self._restored = {"days": 0, "today": 0, "last": ""}
        self._restore_history()
        # 启动时刻：早于这个时间的历史记录只入档、不推送。
        # 全新部署时首轮会拉回十几条历史，若直接推给下游，会把旧口令重放一遍
        # ——「打开洗干一体机」这种是会真的去开设备的。
        self._started = time.time()
        self._logged_in_warned = False

    # ---------------- 日志 ----------------
    def log(self, msg, level="info"):
        line = {"t": time.strftime("%m-%d %H:%M:%S"), "level": level, "msg": str(msg)}
        with self._lock:
            self.logs.append(line)
        print("[%s] %s" % (line["t"], msg), flush=True)

    def tail(self, n=80):
        with self._lock:
            return list(self.logs)[-n:]

    # ---------------- 去重 ----------------
    def _records_dir(self):
        d = os.path.join(DATA_DIR, "records")
        os.makedirs(d, exist_ok=True)
        return d

    def _restore_history(self):
        """重启后把「最后一条」和当日条数回填，顺便重建去重集合。

        这两个值原先只在内存里，容器一重启状态页就全空：
        最后一条显示「—」、计数从 0 开始，看起来像一条都没采到。
        这里从最近的 jsonl 回溯，页面一打开就有内容。
        """
        d = os.path.join(DATA_DIR, "records")
        if not os.path.isdir(d):
            return
        names = sorted(n for n in os.listdir(d)
                       if n.startswith("heard-") and n.endswith(".jsonl"))
        if not names:
            return
        today = "heard-%s.jsonl" % time.strftime("%Y-%m-%d")
        last, today_n = None, 0
        # 只读最近两个文件：去重集合够用，跨天边界也能覆盖到
        for name in names[-2:]:
            try:
                with open(os.path.join(d, name), encoding="utf-8") as f:
                    for line in f:
                        try:
                            obj = json.loads(line)
                        except Exception:
                            continue
                        rid = obj.get("rid")
                        if rid:
                            self._known.add(rid)
                        if name == today:
                            today_n += 1
                        last = obj
            except OSError:
                continue
        if last:
            self.state["last_record"] = last
        if today_n:
            self.state["records"] = today_n
        self.state["today"] = today_n
        self._restored = {"days": len(names), "today": today_n,
                          "last": str((last or {}).get("query") or "")[:40]}

    # ---------------- 生命周期 ----------------
    def start(self):
        with self._lock:
            if self._thread and self._thread.is_alive():
                return False
            self._stop.clear()
            self._thread = threading.Thread(target=self._loop, daemon=True,
                                            name="poller")
            self._thread.start()
            return True

    def stop(self):
        self._stop.set()
        with self._lock:
            self.token = None

    @property
    def alive(self):
        return bool(self._thread and self._thread.is_alive())

    # ---------------- 主循环 ----------------
    def _need_login(self):
        return not (self.cfg.user_id and self.cfg.pass_token and self.cfg.client_id)

    def _refresh_token(self):
        out = xiaomi.service_login(self.cfg.user_id, self.cfg.pass_token,
                                   self.cfg.client_id)
        if out.get("pass_token") and out["pass_token"] != self.cfg.pass_token:
            self.cfg.set_user(self.cfg.user_id or out.get("user_id"),
                              out["pass_token"], self.cfg.client_id)
            self.log("passToken 已续期")
        self.token = out["service_token"]
        self.token_at = time.time()
        self.log("serviceToken 已刷新")

    def _resolve_device(self):
        dev = self.cfg.get("device", default={}) or {}
        if dev.get("mina_id") and dev.get("hardware"):
            return dev
        did = dev.get("miot_did")
        if not did:
            raise xiaomi.XiaomiError("还没有选择音箱")
        for d in xiaomi.device_list(self.cfg.user_id, self.token, self.cfg.client_id):
            if str(d.get("miotDID")) == str(did):
                dev = {"miot_did": str(did), "mina_id": d.get("deviceID") or "",
                       "hardware": d.get("hardware") or "", "name": d.get("name") or ""}
                self.cfg.patch({"device": dev})
                self.log("已解析音箱：%s（%s）" % (dev["name"], dev["hardware"]))
                return dev
        raise xiaomi.XiaomiError("设备列表里没找到这台音箱，请重新选择")

    def _loop(self):
        self.state["running"] = True
        if self._restored["today"] or self._restored["last"]:
            self.log("已载入历史：今日 %d 条，最后一条「%s」"
                     % (self._restored["today"], self._restored["last"] or "(无)"))
        self.log("采集启动")
        try:
            while not self._stop.is_set():
                if self._need_login():
                    self.state["running"] = False
                    if not self._logged_in_warned:
                        self.log("未登录，等待扫码", "warn")
                        self._logged_in_warned = True
                    time.sleep(5)
                    self.state["running"] = True
                    continue
                self._logged_in_warned = False
                try:
                    if self.token is None or time.time() - self.token_at > REFRESH:
                        self._refresh_token()
                    dev = self._resolve_device()
                    recs = xiaomi.conversations(
                        self.cfg.user_id, self.token, self.cfg.client_id,
                        dev["mina_id"], dev["hardware"],
                        int(self.cfg.get("poller", "limit", default=10)))
                    self._handle(recs)
                    self.state["last_ok"] = int(time.time())
                    self.state["last_error"] = ""
                except Exception as exc:
                    msg = str(exc)[:200]
                    self.state["last_error"] = msg
                    self.log("出错：%s" % msg, "error")
                    self.token = None            # 下轮重新换 token
                    time.sleep(min(30, 5 + len(msg) // 20))
                    continue
                self._stop.wait(max(1.0, float(
                    self.cfg.get("poller", "interval", default=1.5))))
        finally:
            self.state["running"] = False
            self.log("采集停止")

    def _handle(self, recs):
        new = []
        for r in reversed(recs or []):
            item = xiaomi.normalize(r)
            rid = item.get("rid")
            if not rid or rid in self._known:
                continue
            self._known.add(rid)
            new.append(item)
        if len(self._known) > MAX_KNOWN:
            self._known = set(list(self._known)[-MAX_KNOWN // 2:])
        cutoff = self._started - 10        # 10 秒容忍：启动瞬间刚说的话仍算新
        skipped = 0
        for item in new:
            self.state["records"] += 1
            self.state["last_record"] = item
            self._write_jsonl(item)
            if self._epoch(item) < cutoff:
                skipped += 1
                continue
            self.log("听到：%s → 小爱：%s"
                     % (item["query"], (item["answer"] or "(无)")[:30]))
            self._push(item)
        if skipped:
            self.log("首轮历史 %d 条：只入档不推送（避免重放旧口令）" % skipped)

    @staticmethod
    def _epoch(item):
        """记录里的本地时间字符串 → 时间戳，失败返回 0。"""
        try:
            return time.mktime(time.strptime(str(item.get("t")), "%Y-%m-%dT%H:%M:%S"))
        except Exception:
            return 0.0

    def _write_jsonl(self, item):
        if not self.cfg.get("sinks", "jsonl", "enabled", default=True):
            return
        try:
            day = time.strftime("%Y-%m-%d")
            with open(os.path.join(self._records_dir(), "heard-%s.jsonl" % day),
                      "a", encoding="utf-8") as f:
                f.write(json.dumps(item, ensure_ascii=False) + "\n")
        except Exception as exc:
            self.log("写文件失败：%s" % exc, "error")

    def _push(self, item):
        wh = self.cfg.get("sinks", "webhook", default={}) or {}
        if not wh.get("enabled") or not wh.get("url"):
            return
        self.push(item, wh)

    def push(self, item, wh=None):
        """推送一条到 webhook。抛异常给调用方（测试推送要用）。"""
        wh = wh or (self.cfg.get("sinks", "webhook", default={}) or {})
        url = wh.get("url")
        if not url:
            raise ValueError("webhook 地址为空")
        data = json.dumps(item, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=data, method="POST")
        req.add_header("Content-Type", "application/json")
        urllib.request.urlopen(req, timeout=float(wh.get("timeout") or 8)).read()
        self.state["pushed"] += 1

    def snapshot(self):
        s = dict(self.state)
        s["alive"] = self.alive
        # 已经叫停但线程还没退（可能正卡在 sleep 里）——前端据此把按钮先切过去
        s["stopping"] = self._stop.is_set() and self.alive
        s["token_age"] = int(time.time() - self.token_at) if self.token_at else None
        return s
