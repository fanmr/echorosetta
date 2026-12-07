"""重启/升级后「历史还在不在」的回归测试：不装 HA，纯标准库。

要保证的三件事：
  1. 「最近听到」不是空的 —— 从 records/*.jsonl 回填最近 12 条，且只认 24 小时内
     （音箱会重发几天前的老记录，回填不能把这些当成「最近」）；
  2. 去重集合从**所有**历史文件重建 —— 否则一重启，音箱补推的老记录会再入档一次；
  3. 日志与执行回执落盘 —— 升级后日志页、状态页的链路不该清空。

跑法：python scripts/test_persist.py
"""

import importlib
import json
import os
import shutil
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix="echorosetta-persist-")
# 必须在 import app.* 之前设：config / trace 在模块加载时就把 DATA_DIR 定下来了
os.environ["DATA_DIR"] = TMP
sys.path.insert(0, ROOT)

from app import trace  # noqa: E402
from app.config import Config  # noqa: E402
from app.poller import Poller  # noqa: E402

ok, bad = [], []


def check(name, cond, detail=""):
    (ok if cond else bad).append(name)
    print(("  ok  " if cond else "  FAIL") + "  " + name + ("" if cond else "   → %s" % (detail,)))


def rec(rid, when, query="打开北卧空调"):
    return {"t": when, "query": query, "answer": "好的", "rid": rid,
            "device": {"name": "客厅音箱", "miot_did": "1177303034",
                       "mina_id": "fa0e2148", "hardware": "L17A"}}


def write_day(day, rows):
    d = os.path.join(TMP, "records")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "heard-%s.jsonl" % day), "a", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


today = time.strftime("%Y-%m-%d")
yday = time.strftime("%Y-%m-%d", time.localtime(time.time() - 86400))
days_ago = time.strftime("%Y-%m-%d", time.localtime(time.time() - 2 * 86400))
t_today = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(time.time() - 600))
t_yday = yday + "T21:30:00"
t_old = days_ago + "T18:31:00"

print("\n== 1. 回填「最近听到」 ==")
# 老记录：两天前说过，今天被音箱补推了一次（同 rid、老时间）——正是踩过的坑
write_day(days_ago, [rec("old-1", t_old, "关闭家庭影院")])
write_day(yday, [rec("y-1", t_yday, "打开家庭影院")])
write_day(today, [rec("n-1", t_today, "打开北卧空调"),
                  rec("old-1", t_old, "关闭家庭影院")])   # 补推的重复，时间还是老的

cfg = Config(os.path.join(TMP, "config.json"))
p = Poller(cfg)

rids = [r.get("rid") for r in p.state["recent"]]
check("今天那句回填进「最近听到」", "n-1" in rids, rids)
check("昨天的也回填（不要求只有今天）", "y-1" in rids, rids)
check("补推的老记录不进「最近听到」", "old-1" not in rids, rids)
check("时间顺序由旧到新（前端倒序显示）", rids == ["y-1", "n-1"], rids)
check("回填的条目带 restored 标记", all(r.get("restored") for r in p.state["recent"]), p.state["recent"])
check("last_record 也回填了", (p.state["last_record"] or {}).get("rid") == "n-1", p.state["last_record"])
check("今日条数按今天文件算", p.state["records"] == 2, p.state["records"])

print("\n== 2. 去重集合覆盖全部历史 ==")
check("两天前的 rid 在去重集合里", "old-1" in p._known)
check("昨天的 rid 在去重集合里", "y-1" in p._known)

# 音箱再补推一次老记录：不该被当成新记录
p._handle([{"query": "关闭家庭影院", "answers": [], "time": 0,
            "requestId": "old-1"}])
check("重推的老记录被去重挡住", p.state["records"] == 2, p.state["records"])

print("\n== 3. 日志落盘与回填 ==")
p.log("重启前的日志")
p.log("出错的那条", "error")
log_dir = os.path.join(TMP, "logs")
files = [n for n in os.listdir(log_dir) if n.endswith(".jsonl")] if os.path.isdir(log_dir) else []
check("日志写进了 data/logs", len(files) == 1, files)
if files:
    with open(os.path.join(log_dir, files[0]), encoding="utf-8") as f:
        saved = [json.loads(x) for x in f if x.strip()]
    check("日志文件里有两行", len(saved) == 2, saved)
    check("级别也存住了", (saved[-1] or {}).get("level") == "error", saved)

# 新进程：另起一个 Poller，日志应当被读回来
p2 = Poller(Config(os.path.join(TMP, "config.json")))
logged = [x["msg"] for x in p2.tail(80)]
check("重启后日志页不是空的", "重启前的日志" in logged, logged)
check("回填条数记在 _restored 里", p2._restored.get("logs") == 2, p2._restored)

# 清理策略：超过保留期的文件要删掉
old_log = os.path.join(log_dir, "app-2020-01-01.jsonl")
with open(old_log, "w", encoding="utf-8") as f:
    f.write("{}\n")
os.remove(os.path.join(log_dir, files[0]))     # 让下一次 log() 走「新文件」分支
p2.log("换天了")
check("超过 7 天的日志被清掉", not os.path.exists(old_log))

print("\n== 4. 执行回执落盘 ==")
trace.put({"rid": "tr-1", "query": "打开北卧空调", "hush": {"ok": True, "text": "好"},
           "action": {"name": "北卧空调", "verb": "on", "service": "switch.turn_on"},
           "verify": {"ok": True}})
check("回执文件写出来了", os.path.exists(os.path.join(TMP, "traces.json")))
# 模拟重启：模块重载后内存清空，从文件读回来
trace = importlib.reload(trace)
got = trace.get("tr-1")
check("重启后回执还在", isinstance(got, dict) and got.get("rid") == "tr-1", got)
check("动作与结果一起回来了",
      (got or {}).get("action", {}).get("name") == "北卧空调"
      and (got or {}).get("verify", {}).get("ok") is True, got)
check("没存过的 rid 返回 None", trace.get("nope") is None)

shutil.rmtree(TMP, ignore_errors=True)
print("\n%d 项通过，%d 项失败" % (len(ok), len(bad)))
if bad:
    print("失败：", bad)
    sys.exit(1)
