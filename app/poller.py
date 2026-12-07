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
GAP_MIN = 0.15              # 台间最小间隔：再小请求就挤到一起了
GAP_MAX = 1.0               # 台间最大间隔：别为了一台音箱等太久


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
            # 最近几条：回执（HA 那个「动了谁、成没成」）要几秒才回来，
            # 那时 last_record 早换成下一句了。留着这几条，回执到了才挂得上。
            "recent": [],
            # webhook 推送失败单独记：音箱在正常采集，只是下游没收到
            "last_push_error": "",
            # 每台音箱单独记状态：一台出错不该让整页都显示「错误」
            "devices": [],
            # 上一轮的实际周期（含请求与轮末等待）：台数多时它会被拉长
            "cycle": 0,
        }
        self._known = set()
        self._restored = {"days": 0, "today": 0, "last": ""}
        self._restore_history()
        # 启动时刻：早于这个时间的历史记录只入档、不推送。
        # 全新部署时首轮会拉回十几条历史，若直接推给下游，会把旧口令重放一遍
        # ——「打开洗干一体机」这种是会真的去开设备的。
        self._started = time.time()
        self._logged_in_warned = False
        self._bad_warned = set()
        self._last_error_logged = None
        self._push_err_at = 0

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

    def _resolve_devices(self):
        """选中的音箱 → 可轮询的列表（缺 mina_id / hardware 的现查一次补齐）。

        设备列表只在确实有音箱缺字段时才请求，否则会变成每轮多打一次接口；
        补齐后立刻回写配置，下一轮就不用再查。
        """
        devs = self.cfg.devices
        if not devs:
            raise xiaomi.XiaomiError("还没有选择音箱")
        if all(d["mina_id"] and d["hardware"] for d in devs):
            return devs
        rows = xiaomi.device_list(self.cfg.user_id, self.token, self.cfg.client_id)
        by_did = {str(r.get("miotDID")): r for r in rows}
        out, changed, missing = [], False, []
        for d in devs:
            if d["mina_id"] and d["hardware"]:
                out.append(d)
                continue
            r = by_did.get(d["miot_did"])
            if not r:
                # 留着它（mina_id 仍为空），由 _poll_device 标成「找不到」，
                # 这样状态页能看见是哪台掉了，其余音箱照常采集
                missing.append(d)
                out.append(d)
                continue
            fixed = {"miot_did": d["miot_did"], "mina_id": r.get("deviceID") or "",
                     "hardware": r.get("hardware") or "",
                     "name": d["name"] or r.get("name") or ""}
            if fixed != d:
                changed = True
                self.log("已解析音箱：%s（%s）" % (fixed["name"], fixed["hardware"]))
            out.append(fixed)
        if changed:
            self.cfg.set_devices(out)
        if missing:
            # 一台找不到不该拖累其他音箱；但只提示一次，别每轮刷屏
            msg = "设备列表里没找到「%s」，请到「音箱」页重新选择" % "、".join(
                d["name"] or d["miot_did"] for d in missing)
            if msg not in self._bad_warned:
                self._bad_warned.add(msg)
                self.log(msg, "warn")
        return out

    # ---------------- 多台音箱 ----------------
    @property
    def _multi(self):
        return len(self.cfg.devices) > 1

    @property
    def _interval(self):
        return max(1.0, float(self.cfg.get("poller", "interval", default=1.5)))

    def _device_gap(self, n):
        """台与台之间隔多久：把「整轮节奏」摊到各台，而不是每台固定 0.3 秒。

        原先固定 0.3 秒 + 轮末再等 interval，N 台的每台周期是
        N×(0.3 + 请求耗时) + interval —— 5 台就 2 秒开外，10 台接近 5 秒，
        设的 1.5 秒完全失去意义。

        现在 gap = interval / N：一轮总耗时 ≈ interval（请求本身耗时另算），
        每台仍是「每 interval 被拉一次」。上下限是为了别让请求挤在一起，
        也别为了一台音箱干等太久。
        """
        if n <= 1:
            return 0.0
        return max(GAP_MIN, min(GAP_MAX, self._interval / n))

    def _tag(self, dev):
        """多台时给日志加前缀，否则看不出是哪台在说话/报错。"""
        name = (dev or {}).get("name") or (dev or {}).get("miot_did")
        if not name or not self._multi:
            return ""
        return "[%s] " % name

    def _device_state(self, dev):
        """取（必要时新建）某台音箱的运行状态。"""
        did = str((dev or {}).get("miot_did") or "")
        with self._lock:
            for row in self.state["devices"]:
                if row.get("miot_did") == did:
                    row["name"] = (dev or {}).get("name") or row.get("name") or did
                    row["hardware"] = (dev or {}).get("hardware") or row.get("hardware") or ""
                    return row
            row = {"miot_did": did,
                   "name": (dev or {}).get("name") or did,
                   "hardware": (dev or {}).get("hardware") or "",
                   "ok": None, "last_ok": 0, "last_error": "", "records": 0}
            self.state["devices"].append(row)
            return row

    def _sync_devices(self, devs):
        """状态列表跟着「当前选中的音箱」走，取消选择的那台不再显示。"""
        keep = {str(d.get("miot_did") or "") for d in devs}
        with self._lock:
            self.state["devices"] = [r for r in self.state["devices"]
                                     if r.get("miot_did") in keep]

    def _error(self, msg, dev=None):
        """同一条错误连续出现时只记一次，别把日志刷满。"""
        key = (self._tag(dev), msg)
        with self._lock:
            dup = key == self._last_error_logged
            self._last_error_logged = key
        if not dup:
            self.log("%s出错：%s" % (self._tag(dev), msg), "error")

    def _poll_device(self, dev):
        """拉一台音箱的记录。单台失败只记在自己头上，不影响别的音箱。"""
        st = self._device_state(dev)
        if not (dev.get("mina_id") and dev.get("hardware")):
            msg = "在设备列表里没找到这台音箱，请到「音箱」页重新选择"
            st["ok"] = False
            st["last_error"] = msg
            with self._lock:
                self.state["last_error"] = msg
            return False
        try:
            recs = xiaomi.conversations(
                self.cfg.user_id, self.token, self.cfg.client_id,
                dev["mina_id"], dev["hardware"],
                int(self.cfg.get("poller", "limit", default=10)))
            self._handle(recs, dev)
        except Exception as exc:
            msg = str(exc)[:200]
            st["ok"] = False
            st["last_error"] = msg
            with self._lock:
                self.state["last_error"] = msg
            self._error(msg, dev)
            return False
        st["ok"] = True
        st["last_ok"] = int(time.time())
        st["last_error"] = ""
        return True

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
                    devs = self._resolve_devices()
                    self._sync_devices(devs)
                    t0 = time.time()
                    gap = self._device_gap(len(devs))
                    ok_n = 0
                    broke = False
                    for i, dev in enumerate(devs):
                        if self._stop.is_set():
                            broke = True
                            break
                        if self._poll_device(dev):
                            ok_n += 1
                        if i < len(devs) - 1:
                            self._stop.wait(gap)
                    if broke:
                        # 被叫停时这轮是残的：别拿它的耗时覆盖「上轮」，也别再等
                        break
                    if not ok_n:
                        # 一台都没成功：多半是 token 失效，抛出去让外层重置后重试
                        raise xiaomi.XiaomiError(self.state["last_error"] or "所有音箱都拉取失败")
                    self.state["last_ok"] = int(time.time())
                    self.state["last_error"] = ""
                    if ok_n == len(devs):
                        # 全部正常才清「已提示过」的记号：
                        # 一台长期坏、另一台正常时，坏的那台不该每轮都刷一条
                        with self._lock:
                            self._last_error_logged = None
                except Exception as exc:
                    msg = str(exc)[:200]
                    self.state["last_error"] = msg
                    self._error(msg)
                    self.token = None            # 下轮重新换 token
                    if self._stop.is_set():
                        # 正要停：别在退出前还睡 5~30 秒，前端会一直显示「停止中」
                        break
                    time.sleep(min(30, 5 + len(msg) // 20))
                    continue
                # 轮末补足到设定的间隔：一轮已经跑超了（台数多 / 接口慢）就不再多等，
                # 这时每台本来就已经超过设定周期了，再等只会更慢
                elapsed = time.time() - t0
                rest = max(0.0, self._interval - elapsed)
                # 记「一轮的实际周期」（含轮末等待），而不是纯请求耗时：
                # 后者在请求很快时接近 0，页面上看不出节奏
                self.state["cycle"] = round(elapsed + rest, 2)
                self._stop.wait(rest)
        finally:
            self.state["running"] = False
            self.log("采集停止")

    def _handle(self, recs, dev=None):
        new = []
        for r in reversed(recs or []):
            item = xiaomi.normalize(r, dev)
            rid = item.get("rid")
            if not rid or rid in self._known:
                continue
            self._known.add(rid)
            new.append(item)
        if len(self._known) > MAX_KNOWN:
            self._known = set(list(self._known)[-MAX_KNOWN // 2:])
        cutoff = self._started - 10        # 10 秒容忍：启动瞬间刚说的话仍算新
        skipped = 0
        st = self._device_state(dev) if dev else None
        for item in new:
            self.state["records"] += 1
            if st is not None:
                st["records"] += 1
            self.state["last_record"] = item
            recent = self.state["recent"]
            recent.append(item)
            del recent[:-12]          # 只留最近 12 条，够回执追上就行
            self._write_jsonl(item)
            if self._epoch(item) < cutoff:
                skipped += 1
                continue
            self.log("%s听到：%s → 小爱：%s"
                     % (self._tag(dev), item["query"], (item["answer"] or "(无)")[:30]))
            self._push(item)
        if skipped:
            self.log("%s首轮历史 %d 条：只入档不推送（避免重放旧口令）"
                     % (self._tag(dev), skipped))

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
        try:
            self.push(item, wh)
        except Exception as exc:
            # 下游挂了不该算「这台音箱出错」：记录已经入档，只是没推出去。
            # 用 _error 去重，别每 1.5 秒刷一条一样的报错。
            msg = str(exc)[:150]
            with self._lock:
                self.state["last_push_error"] = msg
                now = time.time()
                # 下游挂掉时每条记录都会失败，最多每分钟提示一次
                quiet = now - self._push_err_at < 60
                self._push_err_at = now
            if not quiet:
                self.log("webhook 推送失败：%s" % msg, "error")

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
        with self._lock:
            self.state["last_push_error"] = ""
            self._push_err_at = 0

    def snapshot(self):
        with self._lock:
            s = dict(self.state)
            # state 里只有 devices 是可变列表，拷一份再给接口层，
            # 免得采集线程 append 的时候正好在遍历
            s["devices"] = [dict(r) for r in self.state["devices"]]
            s["recent"] = [dict(r) for r in self.state["recent"][-12:]]
        s["alive"] = self.alive
        # 已经叫停但线程还没退（可能正卡在 sleep 里）——前端据此把按钮先切过去
        s["stopping"] = self._stop.is_set() and self.alive
        s["token_age"] = int(time.time() - self.token_at) if self.token_at else None
        s["interval"] = self._interval
        s["device_gap"] = round(self._device_gap(len(self.cfg.devices)), 2)
        return s
