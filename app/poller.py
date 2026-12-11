"""采集循环：轮询小爱对话记录 → 去重 → 落盘 / 推送。"""

import collections
import json
import os
import threading
import time
import urllib.request

from . import net, xiaomi
from .config import DATA_DIR

REFRESH = 4 * 3600          # serviceToken 4 小时换一次
MAX_KNOWN = 5000            # 去重集合上限
GAP_MIN = 0.15              # 台间最小间隔：再小请求就挤到一起了
FLAKY_TRIES = 3             # code=999 时同一轮最多试几次（约 13% 的请求会撞上）
FLAKY_GAP = 0.4             # 两次之间隔多久：实测单次抖动 ≤1 秒，0.4 秒够躲过去
FLAKY_LOUD_AFTER = 4.0      # 抖动连续超过这么久才记一条日志：单次的根本不报
GAP_MAX = 1.0               # 台间最大间隔：别为了一台音箱等太久
RECENT_KEEP = 12            # 内存里留几条「最近听到」（界面显示 3 条，其余给回执追）
RECENT_FRESH = 24 * 3600    # 回填时只认这么久以内的记录：音箱会重发几天前的老记录
LOG_KEEP_DAYS = 7           # 日志文件保留几天
RETRY_LOG_GAP = 600         # 「网络抖了一下」这条最多 10 分钟记一次，别自己刷屏
FAIL_LOUD = 3               # 连续失败几次才升级成 error
QUEUE_MAX = 50              # 推送失败待重试的记录上限
QUEUE_TRIES = 6             # 一条最多重试几次
QUEUE_TTL = 180             # 超过这么久就别补推了：用户早忘了，突然执行比不执行更吓人
QUEUE_STEPS = (1, 2, 5, 10, 20, 30)   # 每次失败后等多久再试
QUIET_AFTER = 600           # 一台音箱这么久没听到话就算「安静」（10 分钟）
SLOW_INTERVAL = 1.0         # 安静时也不放慢（原来放到 6 秒，实测有害）。
                            # 放慢惩罚的恰恰是「久不说话后的第一句」——那一次最需要快：
                            # 6 秒会把小爱整句放完，2 秒也会让它多半句（20:09 客厅剩 4 个字，
                            # 紧接着 20:10 不放慢的那次只剩 1 个字）。留着常量，以后要开只改这里


def _brief(exc):
    """把 `<urlopen error [Errno 101] Network unreachable>` 压成一句人话。"""
    msg = str(exc)
    if msg.startswith("<urlopen error "):
        msg = msg[len("<urlopen error "):]
        msg = msg[:-1] if msg.endswith(">") else msg
    return msg[:80]


def _flaky(exc):
    """小米的 code=999：服务端抖了一下，不是登录态坏了，也不是这台音箱坏了。

    实测**约 12~13% 的请求**会撞上（1 秒一轮、两台音箱，6 分钟 84 次），
    和请求频率无关，北卧那台 L05C 更明显一点。单次抖动很短（≤1 秒），
    所以同一轮里隔 0.4 秒重发基本都能躲过去 —— 连撞三次的概率 0.13³ ≈ 0.2%，
    28 小时里 111 次，和实测完全对得上。**这个重试是必须留着的**：
    曾经误以为它没用（把 111 当成「全部 999」而不是「重试三次仍失败的残余」）
    删掉过一版，结果每 8 次请求就白丢一轮，采集节奏直接塌了。

    真正不能做的是把它当「登录态失效」：以前一轮里一台都没拉到时就会换 token，
    而每台各自排期、同一轮常常只有一台到点，一次抖动就能骗掉一个好 token。
    """
    return isinstance(exc, xiaomi.XiaomiError) and "code=999" in str(exc)


class Poller:
    def __init__(self, cfg):
        self.cfg = cfg
        self._stop = threading.Event()
        self._thread = None
        self._queue_thread = None
        self._lock = threading.RLock()
        self._log_lock = threading.Lock()   # 日志文件也要串行：HA 回执是另一个线程写的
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
            # 推送失败待重试：HA 重启、网络抖一下都只几十秒，扔了就永久丢了
            "queue": 0,
            "queue_dropped": 0,     # 累计丢弃（超时或超次数），界面据此看出有东西没送到
            # 小米 code=999 抖动次数（本次运行累计）：不写日志也要有个数，方便看频率
            "flaky": 0,
            # 每台音箱单独记状态：一台出错不该让整页都显示「错误」
            "devices": [],
            # 上一轮的实际周期（含请求与轮末等待）：台数多时它会被拉长
            "cycle": 0,
        }
        self._known = set()
        self._queue = []             # 推送失败待重试：[{item, tries, next_try, first}]
        self._queue_dropped = 0
        self._restored = {"days": 0, "today": 0, "recent": 0, "logs": 0, "last": ""}
        self._restore_logs()
        self._restore_history()
        self._restore_queue()
        # 启动时刻：早于这个时间的历史记录只入档、不推送。
        # 全新部署时首轮会拉回十几条历史，若直接推给下游，会把旧口令重放一遍
        # ——「打开洗干一体机」这种是会真的去开设备的。
        self._started = time.time()
        self._logged_in_warned = False
        self._bad_warned = set()
        self._retry_logged = 0.0     # 上次记「网络抖了一下」的时间
        self._biz_error = False      # 本轮失败里有没有业务错误（决定要不要换 token）
        self._round_device_failed = False
        self._fail_streak = 0        # 连续多少轮一台都没成功
        self._push_err_at = 0

    # ---------------- 日志 ----------------
    @staticmethod
    def _log_dir():
        d = os.path.join(DATA_DIR, "logs")
        os.makedirs(d, exist_ok=True)
        return d

    def log(self, msg, level="info"):
        line = {"t": time.strftime("%m-%d %H:%M:%S"), "level": level, "msg": str(msg)}
        with self._lock:
            self.logs.append(line)
        print("[%s] %s" % (line["t"], line["msg"]), flush=True)
        self._write_log(line)

    def _write_log(self, line):
        """日志也落一份盘：重启/升级后，日志页还能看到之前发生过什么。

        只放内存的话，升级一次日志就全清空了 —— 恰恰是最需要回看的时候。
        按天一个文件（data/logs/app-YYYY-MM-DD.jsonl），保留最近 7 天。
        写失败只吞掉：日志丢了不该把采集带崩。
        """
        try:
            d = self._log_dir()
            path = os.path.join(d, "app-%s.jsonl" % time.strftime("%Y-%m-%d"))
            with self._log_lock:            # 采集线程与 HTTP（HA 回执）都会写，别让两行搅在一起
                fresh = not os.path.exists(path)
                with open(path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(line, ensure_ascii=False) + "\n")
            if fresh:
                self._prune_logs(d)
        except Exception:
            pass

    @staticmethod
    def _prune_logs(d):
        """只留最近 LOG_KEEP_DAYS 天，别让日志把磁盘吃满。"""
        cutoff = time.strftime("%Y-%m-%d",
                               time.localtime(time.time() - LOG_KEEP_DAYS * 86400))
        try:
            for name in os.listdir(d):
                if not (name.startswith("app-") and name.endswith(".jsonl")):
                    continue
                if name[4:-6] < cutoff:      # app-2026-12-01.jsonl → 日期部分
                    os.remove(os.path.join(d, name))
        except OSError:
            pass

    def _restore_logs(self):
        """把上次运行的最后几百行读回内存，重启后日志页不是空的。"""
        try:
            d = self._log_dir()
        except OSError:
            return
        names = sorted(n for n in os.listdir(d)
                       if n.startswith("app-") and n.endswith(".jsonl"))
        rows = []
        for name in names[-2:]:     # 跨天时前半段在昨天的文件里
            try:
                with open(os.path.join(d, name), encoding="utf-8") as f:
                    for line in f:
                        try:
                            obj = json.loads(line)
                        except Exception:
                            continue
                        if isinstance(obj, dict) and obj.get("msg") is not None:
                            rows.append(obj)
            except OSError:
                continue
        with self._lock:
            for row in rows[-self.logs.maxlen:]:
                self.logs.append(row)
        self._restored["logs"] = min(len(rows), self.logs.maxlen)

    def tail(self, n=80):
        with self._lock:
            return list(self.logs)[-n:]

    # ---------------- 去重 ----------------
    def _records_dir(self):
        d = os.path.join(DATA_DIR, "records")
        os.makedirs(d, exist_ok=True)
        return d

    def _restore_history(self):
        """重启后把「最近听到」、当日条数和去重集合回填。

        这些原先只在内存里，容器一重启（升级必重启）状态页就全空：
        「最近听到」没了、日志没了、最后一条显示「—」，看起来像一条都没采到。
        记录其实都在 jsonl 里，这里读回来。

        去重集合要从**所有**历史文件重建，不能只读最近两个：
        音箱偶尔会把几天前的老记录重发一遍（离线后补推），只认最近两天的话，
        一重启这些老记录就会被当成新记录再入档一次 —— 界面上冒出「前天 18:31」
        的「最近听到」，档案里也出现重复 rid。
        """
        d = os.path.join(DATA_DIR, "records")
        if not os.path.isdir(d):
            return
        names = sorted(n for n in os.listdir(d)
                       if n.startswith("heard-") and n.endswith(".jsonl"))
        if not names:
            return
        today = "heard-%s.jsonl" % time.strftime("%Y-%m-%d")
        fresh_after = time.time() - RECENT_FRESH
        last, today_n, fresh, seen = None, 0, [], set()
        # 从最新的文件往回读：先凑够「最近几条」，再只为去重集合继续翻旧文件
        for name in reversed(names):
            rows = self._read_jsonl(os.path.join(d, name))
            if name == today:
                today_n = len(rows)
            for obj in rows:
                # 「最后一条」按说话时间挑，不按文件里最后一行的位置：
                # 音箱补推老记录时会往文件末尾追加一条几天前的，按行尾取就取错人了
                if last is None or self._epoch(obj) > self._epoch(last):
                    last = obj
                rid = obj.get("rid")
                if rid and len(self._known) < MAX_KNOWN:
                    self._known.add(rid)
            for obj in reversed(rows):       # 同一文件里也从新往旧凑
                if len(fresh) >= RECENT_KEEP:
                    break
                rid = obj.get("rid")
                if (self._epoch(obj) >= fresh_after
                        and (not rid or rid not in seen)):
                    seen.add(rid)
                    fresh.append(obj)
            if last and len(fresh) >= RECENT_KEEP and len(self._known) >= MAX_KNOWN:
                break
        fresh.sort(key=self._epoch)          # 摆回时间顺序，前端倒序显示
        for obj in fresh:
            obj["restored"] = True           # 只给前端看：这条是重启前留下的
        if last:
            self.state["last_record"] = last
        if fresh:
            self.state["recent"] = fresh
        if today_n:
            self.state["records"] = today_n
        self.state["today"] = today_n
        self._restored = {"days": len(names), "today": today_n,
                          "recent": len(fresh), "logs": self._restored.get("logs", 0),
                          "last": str((last or {}).get("query") or "")[:40]}

    @staticmethod
    def _read_jsonl(path):
        rows = []
        try:
            with open(path, encoding="utf-8") as f:
                for line in f:
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    if isinstance(obj, dict) and obj.get("query"):
                        rows.append(obj)
        except OSError:
            pass
        return rows


    # ---------------- 生命周期 ----------------
    def start(self):
        with self._lock:
            if self._thread and self._thread.is_alive():
                return False
            self._stop.clear()
            self._thread = threading.Thread(target=self._loop, daemon=True,
                                            name="poller")
            self._thread.start()
            self._queue_thread = threading.Thread(target=self._queue_loop, daemon=True,
                                                  name="poller-retry")
            self._queue_thread.start()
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
        """台与台之间的最小间隔。

        每台现在按自己的「下次该拉的时间」排期（见 _interval_for），这里只负责
        别把几台挤在同一个瞬间打出去 —— 以前那个「interval / N」是把整轮节奏
        摊给各台，现在节奏归各台自己，间隔就退化成一条防挤下限。
        """
        return GAP_MIN if n > 1 else 0.0

    def _interval_for(self, dev):
        """这台该多久拉一次。现在恒等于设定节奏（默认 1 秒）。

        曾经在这里做「安静放慢」省请求，实测是负优化：安静很久后的第一句
        是我们唯一在意的场景，放慢等于让那一句完整播完才轮到我们压。
        SLOW_INTERVAL 留着但等于 1 秒，以后多台/被限流时再调大。
        """
        st = self._device_state(dev)
        last = float(st.get("last_heard") or 0)
        if last and time.time() - last < QUIET_AFTER:
            return self._interval
        return max(self._interval, SLOW_INTERVAL)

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
                   "ok": None, "last_ok": 0, "last_error": "", "records": 0,
                   "fails": 0, "flaky": 0, "flaky_since": 0.0, "flaky_loud": False,
                   # 排期用：刚启动时给满一个 QUIET_AFTER 的宽限期，
                   # 别一上来就把还没听到过话的音箱判成「安静」
                   "last_heard": time.time(), "next_due": 0.0,
                   "interval": 0.0, "quiet": False}
            self.state["devices"].append(row)
            return row

    def _sync_devices(self, devs):
        """状态列表跟着「当前选中的音箱」走，取消选择的那台不再显示。"""
        keep = {str(d.get("miot_did") or "") for d in devs}
        with self._lock:
            self.state["devices"] = [r for r in self.state["devices"]
                                     if r.get("miot_did") in keep]

    def _error(self, msg, dev=None, fails=1):
        """按「连续失败第几次」分级，别让一次网络抖动就刷红字。

        以前是一失败就 error：容器没有 IPv6 路由、小米的 DNS 又同时给 AAAA，
        网络一抖抛出来的就是 ENETUNREACH，一天十几条红字，看着像服务坏了。
        现在第一次只 warn（下面本来就会重试），第 3 次才升级成 error，
        之后每 30 次提醒一次；中间静默。
        """
        tag = self._tag(dev)
        if fails <= 1:
            self.log("%s出错：%s（下一轮自动重试）" % (tag, msg), "warn")
        elif fails == FAIL_LOUD:
            self.log("%s连续 %d 次出错：%s" % (tag, fails, msg), "error")
        elif fails > FAIL_LOUD and fails % 30 == 0:
            self.log("%s仍然出错（已连续 %d 次）：%s" % (tag, fails, msg), "error")

    def _retry_note(self, exc, attempt, dev):
        """重试成功了：记一条 info 说明抖过一下，但别每 1.5 秒记一次。"""
        now = time.time()
        with self._lock:
            if now - self._retry_logged < RETRY_LOG_GAP:
                return
            self._retry_logged = now
        self.log("%s网络抖了一下（%s），已自动重试成功"
                 % (self._tag(dev), _brief(exc)), "info")

    def _fetch(self, dev):
        return xiaomi.conversations(
            self.cfg.user_id, self.token, self.cfg.client_id,
            dev["mina_id"], dev["hardware"],
            int(self.cfg.get("poller", "limit", default=10)),
            on_retry=lambda exc, n, delay: self._retry_note(exc, n, dev))

    def _poll_device(self, dev):
        """拉一台音箱的记录。

        返回三种结果，调用方要分开看：
          "ok"    —— 拉到了
          "flaky" —— 小米抖了一下（code=999），重试也躲不过，本轮跳过
          "fail"  —— 真失败（网络、登录态、别的原因）
        """
        st = self._device_state(dev)
        if not (dev.get("mina_id") and dev.get("hardware")):
            msg = "在设备列表里没找到这台音箱，请到「音箱」页重新选择"
            st["ok"] = False
            st["last_error"] = msg
            with self._lock:
                self.state["last_error"] = msg
            return "fail"
        for attempt in range(FLAKY_TRIES):
            try:
                recs = self._fetch(dev)
            except Exception as exc:
                if not _flaky(exc):
                    return self._poll_failed(dev, st, exc)
                # 999：抖了一下，隔 0.4 秒再要一次 —— 约 13% 的请求会撞上，
                # 连撞三次才 0.2%，所以这一层重试扛掉了绝大部分
                if attempt + 1 < FLAKY_TRIES and not self._stop.wait(FLAKY_GAP):
                    continue
                return self._poll_failed(dev, st, exc)
            try:
                self._handle(recs, dev)
            except Exception as exc:
                return self._poll_failed(dev, st, exc)
            fails = int(st.get("fails") or 0)
            st["fails"] = 0
            st["ok"] = True
            st["last_ok"] = int(time.time())
            st["last_error"] = ""
            # 抖动结束了：下次再抖重新计时、重新允许报一条
            st["flaky_since"] = 0.0
            st["flaky_loud"] = False
            if fails:
                self.log("%s已恢复（之前连续失败 %d 次）" % (self._tag(dev), fails), "info")
            return "ok"
        return "flaky"

    def _poll_failed(self, dev, st, exc):
        """一次失败怎么记：抖动和真错分开处理。"""
        msg = str(exc)[:200]
        if _flaky(exc):
            # 重试三次还是 999：这一轮跳过（1 秒后的下一轮自然补上）。
            # 不算这台失败（界面别变红）、不换 token（以前就是这么把好 token 扔掉的）。
            now = time.time()
            if not st.get("flaky_since"):
                st["flaky_since"] = now
            st["flaky"] = int(st.get("flaky") or 0) + 1
            with self._lock:
                self.state["flaky"] += 1
            # 单个 999 大约占 13% 的请求，撞上了就跳过、下一轮再拉，
            # 属于完全正常的噪音 —— 一次都不报。只有抖动持续到
            # FLAKY_LOUD_AFTER 秒还没好（跨了好几轮），才记一条；
            # 一次抖动只记一条，恢复后重新算。
            if (not st.get("flaky_loud")
                    and now - float(st["flaky_since"]) >= FLAKY_LOUD_AFTER):
                st["flaky_loud"] = True
                self.log("%s小米抖动超过 %d 秒还没好，这轮跳过，下一轮自动补"
                         % (self._tag(dev), int(FLAKY_LOUD_AFTER)), "info")
            return "flaky"
        fails = int(st.get("fails") or 0) + 1
        st["fails"] = fails
        st["ok"] = False
        st["last_error"] = msg
        with self._lock:
            self.state["last_error"] = msg
        self._round_device_failed = True
        if isinstance(exc, xiaomi.XiaomiError):
            # 只有非 999 的业务错误才可能是登录态坏了（999 是抖动，见上）
            self._biz_error = True
        self._error(msg, dev, fails)
        return "fail"

    def _all_devices_failing(self, devs):
        """所有音箱都在连续失败里吗？

        判断「是不是 token 坏了」不能只看「这一轮一台都没成功」：每台按自己的
        排期拉，同一轮常常只有一台到点，它抖一下就成了「全失败」。必须要求每一台
        自己都背着失败计数，才算整体有问题。
        """
        return bool(devs) and all(
            int(self._device_state(d).get("fails") or 0) > 0 for d in devs)

    def _loop(self):
        self.state["running"] = True
        self.log("采集启动")
        if self._restored["today"] or self._restored["last"]:
            self.log("已载入历史：今日 %d 条 · 最近 %d 条链路 · 日志 %d 行 · 最后一条「%s」"
                     % (self._restored["today"], self._restored["recent"],
                        self._restored["logs"], self._restored["last"] or "(无)"))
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
                    self._biz_error = False
                    self._round_device_failed = False
                    if self.token is None or time.time() - self.token_at > REFRESH:
                        self._refresh_token()
                    devs = self._resolve_devices()
                    self._sync_devices(devs)
                    t0 = time.time()
                    ok_n = 0
                    soft_n = 0
                    polled = 0
                    broke = False
                    for dev in devs:
                        if self._stop.is_set():
                            broke = True
                            break
                        st = self._device_state(dev)
                        # 每台按自己的「下次该拉」排期：慢的那台可以隔一会儿，
                        # 刚说过话的那台还是 1 秒，不必被别的音箱拖着走
                        if time.time() < float(st.get("next_due") or 0):
                            continue
                        if polled:
                            self._stop.wait(GAP_MIN)
                        polled += 1
                        res = self._poll_device(dev)
                        if res == "ok":
                            ok_n += 1
                        elif res == "flaky":
                            soft_n += 1
                        st = self._device_state(dev)
                        iv = self._interval if res == "fail" else self._interval_for(dev)
                        st["interval"] = round(iv, 2)
                        st["quiet"] = iv > self._interval + 0.01
                        st["next_due"] = time.time() + iv
                    if broke:
                        # 被叫停时这轮是残的：别拿它的耗时覆盖「上轮」，也别再等
                        break
                    if polled and not ok_n and not soft_n and self._all_devices_failing(devs):
                        # 一台都没拉到、没有一台是抖动、而且每台都在连续失败里：才可能
                        # 真是 token 坏了。每台独立排期，同一轮常常只有一台到点，光看
                        # 「这轮全失败」会误判（实测 43 次换 token 里 39 次就是这么被
                        # 一次 999 骗的）。
                        raise xiaomi.XiaomiError(
                            self.state["last_error"] or "所有音箱都拉取失败")
                    if ok_n:
                        self.state["last_ok"] = int(time.time())
                        self.state["last_error"] = ""
                        self._fail_streak = 0
                except Exception as exc:
                    msg = str(exc)[:200]
                    self.state["last_error"] = msg
                    if not self._round_device_failed:
                        # 设备级的错误上面已经按台记过了，这里只补「换 token / 设备列表」这类
                        self._error(msg)
                    if self._biz_error:
                        # 只有登录态真失效才重新换 token。网络抖一下跟着换，
                        # 等于在最脆弱的时候再多打一次登录接口
                        self.token = None
                    if self._stop.is_set():
                        # 正要停：别在退出前还睡 5~30 秒，前端会一直显示「停止中」
                        break
                    # 连续全失败时把间隔拉开（5 → 10 → 20 → 30 秒），恢复后立刻回到正常节奏
                    self._fail_streak = min(self._fail_streak + 1, 4)
                    self._stop.wait(min(30, 5 * (2 ** (self._fail_streak - 1))))
                    continue
                # 等到「最早该拉的那台」到点：全都 1 秒时这一等就是 1 秒，
                # 而不是空转一圈又一圈；到点了立刻再跑一轮
                elapsed = time.time() - t0
                dues = [float(self._device_state(d).get("next_due") or 0) for d in devs]
                dues = [d for d in dues if d > 0]
                if dues:
                    rest = max(0.0, min(dues) - time.time())
                else:
                    rest = max(0.0, self._interval - elapsed)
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
        if new and dev is not None:
            # 有动静就立刻回到正常节奏：放慢只该发生在「没人说话」的时候
            st = self._device_state(dev)
            st["last_heard"] = time.time()
            st["quiet"] = False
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
            del recent[:-RECENT_KEEP]  # 只留最近几条，够回执追上就行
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

    # ---------------- 推送重试队列 ----------------
    def _queue_path(self):
        return os.path.join(DATA_DIR, "queue.json")

    def _restore_queue(self):
        """重启后把没推出去的记录捡回来。

        升级、容器重建都会重启采集器，而重启往往和 HA 重启挨着 —— 那正是
        推送最容易失败的时候。不落盘的话，这段时间的口令就永久丢了。
        """
        try:
            with open(self._queue_path(), encoding="utf-8") as f:
                rows = json.load(f)
        except Exception:
            return
        if not isinstance(rows, list):
            return
        now = time.time()
        alive = []
        for r in rows:
            if not isinstance(r, dict) or not isinstance(r.get("item"), dict):
                continue
            # 盘上的东西可能是几小时前存的（采集器停了很久），按 TTL 再筛一遍
            if now - float(r.get("first") or now) > QUEUE_TTL:
                continue
            alive.append({"item": r["item"], "tries": int(r.get("tries") or 0),
                          "next_try": now, "first": float(r.get("first") or now)})
        self._queue = alive[:QUEUE_MAX]
        self.state["queue"] = len(self._queue)
        if alive:
            self.log("补回待重推记录 %d 条（上次没送到）" % len(alive), "warn")

    def _queue_save(self):
        try:
            with self._lock:
                rows = list(self._queue)
            path = self._queue_path()
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(rows, f, ensure_ascii=False)
            os.replace(tmp, path)          # 原子替换：写一半断电不会留下坏文件
        except Exception as exc:
            self.log("存重试队列失败：%s" % exc, "error")

    def _queue_add(self, item):
        """推送失败先存着，别扔。HA 重启、网络抖一下都只几十秒。"""
        now = time.time()
        born = self._epoch(item)
        if born and now - born > QUEUE_TTL:
            # 记录本身就是旧的（比如 HA 挂了好几分钟才恢复）：补推等于突然
            # 执行一句几分钟前的「打开灯」，比不执行更吓人
            with self._lock:
                self._queue_dropped += 1
                self.state["queue_dropped"] = self._queue_dropped
            return
        rid = item.get("rid")
        with self._lock:
            if rid and any(q["item"].get("rid") == rid for q in self._queue):
                return                      # 已经排着了，别重复入队
            if len(self._queue) >= QUEUE_MAX:
                self._queue.pop(0)          # 丢最老的：新的更可能还有意义
                self._queue_dropped += 1
            self._queue.append({"item": item, "tries": 0,
                                "next_try": now + QUEUE_STEPS[0], "first": now})
            self.state["queue"] = len(self._queue)
            self.state["queue_dropped"] = self._queue_dropped
        self._queue_save()

    def _queue_drain(self):
        """按顺序把队列往前推。队头没推成功，后面的不许插队。

        顺序不能乱：「打开灯」失败了、「关闭灯」成功了，重试时反过来就成
        「关了又开」。所以宁可让后面等，也不跳着推。

        发请求不持锁：一次最多卡 8 秒（timeout），持锁会把采集线程堵在后面，
        而采集一停，用户说的话就漏了。
        """
        wh = self.cfg.get("sinks", "webhook", default={}) or {}
        if not wh.get("enabled") or not wh.get("url"):
            return
        while True:
            with self._lock:
                if not self._queue:
                    return
                now = time.time()
                # 先清过期的：队头过期了也得清，否则它永远卡住后面
                alive = [q for q in self._queue if now - q["first"] <= QUEUE_TTL]
                if len(alive) != len(self._queue):
                    self._queue_dropped += len(self._queue) - len(alive)
                    self._queue[:] = alive
                    self.state["queue"] = len(self._queue)
                    self.state["queue_dropped"] = self._queue_dropped
                    self._queue_save()
                    if not self._queue:
                        return
                q = self._queue[0]
                if now < q["next_try"]:
                    return                  # 还没到点
                item, tries = q["item"], q["tries"]

            err = None
            try:
                self.push(item, wh, retry=tries + 1)
            except Exception as exc:        # noqa: BLE001
                err = exc

            with self._lock:
                if self._queue and self._queue[0] is q:
                    if err is None:
                        self._queue.pop(0)
                    else:
                        q["tries"] += 1
                        if q["tries"] >= QUEUE_TRIES:
                            self._queue.pop(0)
                            self._queue_dropped += 1
                self.state["queue"] = len(self._queue)
                self.state["queue_dropped"] = self._queue_dropped
            self._queue_save()

            if err is None:
                self.log("补推成功：%s（第 %d 次）" % (item.get("query"), tries + 1))
                continue                    # 接着推下一条
            if q["tries"] >= QUEUE_TRIES:
                self.log("补推放弃：%s（试了 %d 次，%s）"
                         % (item.get("query"), q["tries"], _brief(err)), "error")
                continue
            with self._lock:
                q["next_try"] = time.time() + QUEUE_STEPS[min(q["tries"], len(QUEUE_STEPS) - 1)]
            return                          # 失败就停一轮，别一条条猛打

    def _queue_loop(self):
        """专门的重推线程。

        为什么不放在采集循环里：一次推送最多卡 8 秒，那 8 秒里采集是停的，
        用户说的下一句就漏了。重试慢一点没人管，采集不能停。
        """
        while not self._stop.is_set():
            try:
                self._queue_drain()
            except Exception as exc:        # noqa: BLE001
                self.log("重试队列出错：%s" % exc, "error")
            self._stop.wait(1.0)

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
            # 存起来等重试。HA 重启要 40~60 秒，网络抖一下更短 —— 这点时间
            # 足够补上，而「打开灯」这种扔了就真的没执行
            self._queue_add(item)

    def push(self, item, wh=None, retry=0):
        """推送一条到 webhook。抛异常给调用方（测试推送要用）。

        retry > 0 表示这是补推，带个 `_retry` 让 HA 那边知道：
        同一条记录可能是「上次其实收到了、只是回包超时」，HA 要按 rid 认出来，
        否则重推一遍会再执行一次设备动作。
        """
        wh = wh or (self.cfg.get("sinks", "webhook", default={}) or {})
        url = wh.get("url")
        if not url:
            raise ValueError("webhook 地址为空")
        # 顺手把自己的地址带上（`_collector`），HA 那边回执就不用猜端口了。
        # 只加在请求体里，落盘的 records 还是原样的记录。
        body = dict(item)
        body["_collector"] = net.collector_meta(url)
        if retry:
            body["_retry"] = retry
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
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
            s["recent"] = [dict(r) for r in self.state["recent"][-RECENT_KEEP:]]
            # 队列里最老的那条等了多久：等太久说明下游一直没起来，界面要能看出来
            s["queue_oldest"] = (int(time.time() - min(q["first"] for q in self._queue))
                                 if self._queue else 0)
        s["alive"] = self.alive
        # 已经叫停但线程还没退（可能正卡在 sleep 里）——前端据此把按钮先切过去
        s["stopping"] = self._stop.is_set() and self.alive
        s["token_age"] = int(time.time() - self.token_at) if self.token_at else None
        s["interval"] = self._interval
        s["slow_interval"] = max(self._interval, SLOW_INTERVAL)
        s["device_gap"] = round(self._device_gap(len(self.cfg.devices)), 2)
        return s
