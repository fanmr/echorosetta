"""执行回执：HA 那边「压了嘴、动了哪台、成没成」的记录。

采集器只负责听 —— 真正干活的是 HA 集成。没有回执，界面上只能显示到
「小爱回了什么」，用户看不出到底有没有被接管、动的哪台、成没成。

集成执行完把整条链路 POST 到 /api/trace，这里按 rid 存住；状态接口再把
它挂到 last_record 上，前端就能画成一条完整的时间线。

只放内存，重启即丢：它本来就是「刚才那几句」的临时解释。历史对话已经
写进 JSONL，缺一条回执不影响存档。
"""

import threading
import time

KEEP = 48          # 只留最近这么几条：够翻，也不会一直涨

_lock = threading.Lock()
_items = {}        # rid -> trace
_order = []        # 插入顺序，用来淘汰最旧的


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
        if rid not in _items:
            _order.append(rid)
            while len(_order) > KEEP:
                _items.pop(_order.pop(0), None)
        _items[rid] = t
    return True


def get(rid):
    """按 rid 取一条；没有就返回 None（前端据此只画前两步）。"""
    if not rid:
        return None
    with _lock:
        t = _items.get(str(rid))
        return dict(t) if t else None


def count():
    with _lock:
        return len(_items)
