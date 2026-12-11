"""HA 接管/控制写进日志的回归测试：不装 HA，纯标准库。

要保证的几件事：
  1. 真动手、等确认、值得看一眼的没接管原因（实体丢了…）都要落一行；
  2. 闲聊、米家设备这类「每句都会来一条」的回执不写 —— 否则日志被顶没了；
  3. 回执会 POST 两次（执行完 / 回查完），重复投递不能写两遍；
  4. 回查没反应要 warn、执行失败要 error，前端靠 level 上色。

跑法：python scripts/test_trace_log.py
"""

import json
import os
import shutil
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix="echorosetta-tracelog-")
os.environ["DATA_DIR"] = TMP          # 必须在 import app.* 之前
sys.path.insert(0, ROOT)

from app import main  # noqa: E402

ok, bad = [], []


def check(name, cond, detail=""):
    (ok if cond else bad).append(name)
    print(("  ok  " if cond else "  FAIL") + "  " + name + ("" if cond else "   → %s" % (detail,)))


def fresh():
    """清空日志，每个用例从一行都没有开始数。"""
    with main.poller._lock:
        main.poller.logs.clear()


def lines():
    return [(l["level"], l["msg"]) for l in main.poller.tail(50)]


def send(body):
    """走和 HTTP 回执同一条路：先拿旧版本，再存新的，再写日志。"""
    prev = main.trace.get(str(body.get("rid") or ""))
    main.trace.put(body)
    main._log_trace(body, prev)
    return prev


DONE = {"rid": "t1", "query": "打开客厅灯", "kind": "done",
        "hush": {"ok": True, "text": "好的，已打开客厅灯"},
        "action": {"ok": True, "name": "客厅灯", "entity_id": "switch.ke_ting",
                   "verb": "on", "service": "switch.turn_on"},
        "at": 1000}
VERIFIED = dict(DONE, verify={"ok": True}, at=1001)
NOT_OK = dict(DONE, rid="t2", query="关闭书房灯", verify={"ok": False}, at=1003,
              action={"ok": True, "name": "书房灯", "entity_id": "switch.shu_fang",
                      "verb": "off", "service": "switch.turn_off"})

print("== 1. 成功接管 ==")
fresh()
send(DONE)
got = lines()
check("写了一条", len(got) == 1, got)
check("是 info", got and got[0][0] == "info", got)
check("说了设备 + 动作 + 接口",
      all(s in got[0][1] for s in ("客厅灯", "打开", "switch.turn_on")), got)
check("带上了补的那句话", "已说「好的，已打开客厅灯」" in got[0][1], got)
check("点出了原话", "「打开客厅灯」" in got[0][1], got)

print("\n== 2. 重复投递不写两遍 ==")
send(VERIFIED)
got = lines()
check("回查那一次只多一行结果", len(got) == 2, got)
send(dict(VERIFIED, at=1002))          # 重试 / 多路回执
check("同样的回执再来一遍不多写", len(lines()) == 2, lines())

print("\n== 3. 回查结果 ==")
check("有反应写了 info", lines()[-1] == ("info", "HA · 客厅灯 打开 → 有反应"), lines()[-1])
fresh()
send(dict(NOT_OK, at=1004))
send(dict(NOT_OK, at=1005))
got = lines()
check("没反应写的是 warn", got[-1][0] == "warn" and "没响应" in got[-1][1], got)
check("接管 + 结果各一行，没有第三行", len(got) == 2, got)

print("\n== 4. 等确认 ==")
fresh()
send({"rid": "t3", "query": "启动洗衣机", "kind": "confirm",
      "hush": {"ok": True, "text": "确定要启动洗衣机吗？要启动，就再说一遍刚才那句"}})
got = lines()
check("写了等你确认", len(got) == 1 and "等你确认" in got[0][1], got)
check("把问句也记下了", "确定要启动洗衣机吗" in got[0][1], got)
send({"rid": "t3", "query": "启动洗衣机", "kind": "confirm",
      "hush": {"ok": True, "text": "确定要启动洗衣机吗？"}})
check("反复问不重复写", len(lines()) == 1, lines())
send({"rid": "t3", "query": "启动洗衣机", "kind": "done",
      "action": {"ok": True, "name": "洗衣机", "verb": "start",
                 "service": "switch.turn_on", "power": True}})
got = lines()
check("确认后动手再写一行", len(got) == 2 and "先开了电源" in got[-1][1], got)

# 机器没在洗 → 集成跳过「确定要关闭吗」。日志得说一句，
# 否则看到「没问就关了」会以为确认那步坏了
fresh()
send({"rid": "t4", "query": "关闭洗衣机", "kind": "done", "idle_off": True,
      "action": {"ok": True, "name": "洗衣机", "verb": "off",
                 "service": "switch.turn_off"},
      "hush": {"ok": True, "text": "好的 · 关了"}})
got = lines()
check("没在洗关闭：说明「没再问」", bool(got) and "没在洗、没再问" in got[0][1], got)
check("没在洗关闭：动作和补话照记",
      bool(got) and all(s in got[0][1] for s in ("关闭", "switch.turn_off")), got)

print("\n== 5. 不记的没接管 ==")
fresh()
send({"rid": "t4", "query": "今天天气怎么样", "why": "no_device"})
send({"rid": "t5", "query": "打开空调", "why": "mi_device"})
send({"rid": "t6", "query": "你好", "why": ""})
send({"rid": "t7", "query": "关灯", "why": "no_verb"})
check("闲聊 / 米家 / 认不出动作都不写", lines() == [], lines())

print("\n== 6. 值得看一眼的没接管 ==")
fresh()
send({"rid": "t8", "query": "打开电视", "why": "entity_missing"})
got = lines()
check("实体丢了写 warn", len(got) == 1 and got[0][0] == "warn", got)
check("原因写得能看懂", "找不到" in got[0][1], got)
send({"rid": "t9", "query": "关灯", "why": "duplicate"})
check("重复只写 info", lines()[-1][0] == "info", lines()[-1])

print("\n== 7. 执行失败 ==")
fresh()
send({"rid": "ta", "query": "打开加湿器", "kind": "done", "error": "Service not found",
      "action": {"ok": False, "name": "加湿器", "verb": "on", "service": "switch.turn_on"}})
got = lines()
check("失败写 error", len(got) == 1 and got[0][0] == "error", got)
check("带了失败原因", "Service not found" in got[0][1], got)

print("\n== 8. 边角料 ==")
fresh()
send({"rid": "tb", "kind": "done", "action": {"ok": True, "entity_id": "switch.x",
                                              "verb": "on", "service": "switch.turn_on"}})
got = lines()
check("没原话也不崩，用实体名", len(got) == 1 and "switch.x" in got[0][1], got)
fresh()
long_q = "把客厅那盏灯打开然后把亮度调到最亮顺便再放一首歌" * 2
send({"rid": "tc", "query": long_q, "why": "entity_missing"})
got = lines()[0][1]
check("长原话截断并加省略号", "…」" in got and len(got) < 80, got)
fresh()
send({"rid": "td", "query": "关闭北卧空调", "why": "duplicate_rid"})
check("duplicate_rid 也认", len(lines()) == 1, lines())
main._log_trace(None, None)            # 不该抛
main._log_trace("不是字典", {})
check("乱喂参数不抛异常", True)

# 落盘也检查一次：日志页读的是 poller，盘上那份是重启后回填的来源
d = os.path.join(TMP, "logs")
names = sorted(os.listdir(d)) if os.path.isdir(d) else []
check("日志落了盘", bool(names), names)
if names:
    with open(os.path.join(d, names[-1]), encoding="utf-8") as f:
        rows = [json.loads(x) for x in f if x.strip()]
    check("盘上有 HA 那几行", any("HA ·" in r.get("msg", "") for r in rows), rows[-3:])

print("\n== 9. HA 集成版本（「关于」页靠它提示去 HA 升级）==")
main.trace.put({"rid": "ag1", "agent": "0.6.0", "at": int(time.time())})
a = main.trace.agent()
check("回执里的版本被记住", a["version"] == "0.6.0", a)
check("带回执条数（0 条 = 没装集成）", a["traces"] >= 1, a)
check("api/version 里带 integration", "integration" in main.api_version(), main.api_version())

main.trace.put({"rid": "ag2", "at": int(time.time())})
check("没带版本的回执不会把已知版本清掉", main.trace.agent()["version"] == "0.6.0",
      main.trace.agent())

# 重启：内存清空，从 traces.json 回填 —— 不用等用户再说一句话
main.trace._loaded = False
with main.trace._lock:
    main.trace._items.clear()
    main.trace._order.clear()
    main.trace._agent.update({"version": "", "at": 0})
a = main.trace.agent()
check("重启后从 traces.json 恢复版本", a["version"] == "0.6.0", a)
check("恢复后回执条数还在", a["traces"] >= 1, a)

# 0.6.0 之前的集成不带 agent：有回执、没版本，前端要说「旧版该更新」而不是「没装」
main.trace._loaded = True      # 假装已加载，别再读盘把版本捞回来
with main.trace._lock:
    main.trace._items.clear()
    main.trace._order.clear()
    main.trace._agent.update({"version": "", "at": 0})
main.trace.put({"rid": "old1", "at": int(time.time())})
a = main.trace.agent()
check("旧版集成：有回执但没有版本", a["version"] == "" and a["traces"] == 1, a)

shutil.rmtree(TMP, ignore_errors=True)
print("\n%d 项通过，%d 项失败" % (len(ok), len(bad)))
if bad:
    print("失败：", bad)
    sys.exit(1)
