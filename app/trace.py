"""执行回执：HA 那边「压了嘴、动了哪台、成没成」的记录。

采集器只负责听 —— 真正干活的是 HA 集成。没有回执，界面上只能显示到
「小爱回了什么」，用户看不出到底有没有被接管、动的哪台、成没成。

集成执行完把整条链路 POST 到 /api/trace，这里按 rid 存住；状态接口再把
它挂到 last_record / recent 上，前端就能画成一条完整的时间线。

回执落一份到 data/traces.json（就几十条，很小）：升级或重启之后，
「最近听到」那几条已经画好的链路不该又变回「还没有收到回传」。
"""

import json
import os
import threading
import time

from .config import DATA_DIR

KEEP = 48          # 只留最近这么几条：够翻，也不会一直涨
PATH = os.path.join(DATA_DIR, "traces.json")

_lock = threading.Lock()
_items = {}        # rid -> trace
_order = []        # 插入顺序，用来淘汰最旧的
_loaded = False
# HA 集成最近一次自报的版本。回执里带 `agent`（0.6.0 起），集成升级后
# 第一句对话就会更新过来；「关于」页拿它和采集器版本比，提示用户去 HA 升级。
_agent = {"version": "", "at": 0}


def _load():
    """启动后第一次用到时读回上次的回执。读不动就当没有，别影响采集。"""
    global _loaded
    if _loaded:
        return
    _loaded = True
    try:
        with open(PATH, encoding="utf-8") as f:
            rows = json.load(f)
    except Exception:
        return
    if not isinstance(rows, list):
        return
    for t in rows[-KEEP:]:
        if not isinstance(t, dict) or not t.get("rid"):
            continue
        rid = str(t["rid"])
        if rid not in _items:
            _order.append(rid)
        _items[rid] = t
        # 重启后不用等下一句对话：回执里记过集成版本，就接着用最后一条
        if t.get("agent"):
            _agent["version"] = str(t["agent"])
            _agent["at"] = int(t.get("at") or 0)


def _save():
    """整份覆盖写（临时文件 + 原子替换），几十条的量，写完就好。"""
    try:
        os.makedirs(os.path.dirname(PATH), exist_ok=True)
        rows = [_items[r] for r in _order if r in _items]
        tmp = PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(rows, f, ensure_ascii=False)
        os.replace(tmp, PATH)
    except Exception:
        pass


def put(t):
    """存一条回执。没有 rid 的直接丢 —— 对不上是哪一句，挂不到任何记录上。"""
    if not isinstance(t, dict):
        return False
    rid = str(t.get("rid") or "").strip()
    if not rid:
        return False
    t = dict(t)
    t["rid"] = rid
    t.setdefault("at", int(time.time()))
    with _lock:
        _load()
        if rid not in _items:
            _order.append(rid)
            while len(_order) > KEEP:
                _items.pop(_order.pop(0), None)
        _items[rid] = t
        if t.get("agent"):
            _agent["version"] = str(t["agent"])
            _agent["at"] = int(time.time())
        _save()
    return True


def get(rid):
    """按 rid 取一条；没有就返回 None（前端据此只画前两步）。"""
    if not rid:
        return None
    with _lock:
        _load()
        t = _items.get(str(rid))
        return dict(t) if t else None


def count():
    with _lock:
        _load()
        return len(_items)


def agent():
    """HA 集成最近一次自报的版本。

    `version` 为空有两种可能，前端要分开说：
      - `traces` 也是 0 → 没装集成，或者从没接管过；
      - `traces` 大于 0 → 集成在回传结果，但它比 0.6.0 旧（那之前不带版本号）。
    """
    with _lock:
        _load()
        return {"version": _agent["version"], "at": _agent["at"], "traces": len(_items)}
