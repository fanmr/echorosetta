"""EchoRosetta：接收对话文本，按界面配置决定是否接管非米家设备。"""

import asyncio
import ipaddress
import logging
import re
import time
import urllib.parse

import voluptuous as vol
import aiohttp

from homeassistant.components import webhook
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store

from . import control
from .const import (
    CONF_ALIASES, CONF_CONFIRM, CONF_ENABLED, CONF_ENTITIES, CONF_HUSH,
    CONF_HUSH_DEFAULT, CONF_MI_ENTITIES, CONF_SPEAKER, CONF_SPEAKERS, CONF_TRACE,
    CONF_VERIFY, DEFAULT_HUSH, DEFAULT_VERIFY, DOMAIN, HUSH_DUCK, HUSH_PAUSE,
    entity_list, norm_hush,
)

# 二次确认：这些词算「同意执行」（比对前先去标点、空白和尾部语气词）
CONFIRM_WORDS = ("好的", "好", "好呀", "好吧", "确定", "确认", "是的", "是", "对",
                 "可以", "行", "嗯", "启动", "开始", "开吧", "执行", "确定启动")
CONFIRM_TTL = 60      # 秒：这么久还没答，就当没这回事

# 集成自己的版本：async_setup_entry 里从 HA 的集成元数据取（就是 manifest.json
# 里那个 version，不在这里再写一份字面量，发版时少一处会漏改的地方）。
# 回执带上它，采集器的「关于」页就能和采集器版本对比、提示去 HA 更新 ——
# 两边版本对不上时，用户本来是完全看不出来的。
_VERSION = ""

# 哪些动作要确认。「打开」不算——那只是通电，跟开灯一样；真正会动起来的是
# 「启动」，真正会打断正在洗的是「关闭」。以前只看「开」，说「打开洗衣机」也会
# 被拦下来问「确定要启动吗」，用户答完机器真开始洗了。
CONFIRM_VERBS = (control.VERB_START, control.VERB_OFF)

# 「关闭」时用来判断机器到底在不在洗。只有这几个值代表**明确没在洗**：
# 对待机、已关机、已结束的机器说「关闭」，关掉不会中断任何事，不值得再问一遍。
# 其余的（暂停 / 预约 / 故障 / 正在洗）一律当「在洗或说不准」，照旧问 ——
# 关错一缸水比多问一句贵得多。取值来自美的 midea_auto_cloud 的 running_status。
IDLE_STATES = frozenset({"off", "standby", "end", "idle"})

# 反问「要 A，还是 B」也要记住，等用户答一句名字（「洗干」）再执行。
# 用户不会答「好的」—— 问的是哪一台，答的自然就是名字。
CHOICE_TTL = 60       # 秒
CHOICE_TRIES = 1      # 没听清时最多再问一遍，问完还不清就不动

# 只喊唤醒词的记录。小爱会为它单独记一条（实测答案是「嗯，你说」「在的」），
# 它既不是指令，也**不该把刚问出去的「确定要启动 X 吗」作废**——不支持连续
# 对话的音箱（北卧 L05C，硬件 L05C 回「目前暂不支持该功能」）恰恰要用户再喊
# 一次唤醒词才能接话，以前这一条一到就把 pending 清了。
WAKE_WORDS = ("小爱", "小爱同学", "小爱小爱", "小爱音箱", "小爱同学小爱同学")

# 执行回执：把「有没有压嘴、动了哪台、成没成」告诉采集器，界面才能画出整条链路。
# 采集器每次推 webhook 会自报地址（`_collector`），照它给的发就行；只有老版本采集器
# 不带这个字段时才退回「来源 IP + 两个标准端口」（宿主机映射 19991、容器直连 8080）。
TRACE_PORTS = (19991, 8080)
TRACE_PATH = "/api/trace"
TRACE_TIMEOUT = 2.0
TRACE_RETRY = 300     # 所有地址都试不通时，这么多秒内不再试（下条指令不会又等超时）
DEDUPE_WINDOW = 8     # 同一句在这么多秒内重复到达，只处理一次
RID_TTL = 60          # 同一个 requestId 在这么多秒内只处理一次
# 补推来的记录用更长的窗口。采集器推送失败会退避重试（最长 3 分钟），而失败
# 有一种是「HA 其实收到了、只是回包超时」—— 那种隔几分钟才重来，60 秒的窗口
# 认不出来，会把同一个「打开灯」再执行一遍。
RID_TTL_RETRY = 600

# 「闪避」档：把音量压到 0，遮住「打断生效前的那一小段」，补话前再恢复。
# 原音量必须落盘 —— 进程崩了或者 HA 重启时音量还停在 0，那台音箱就哑了
# （TrackFerry 也专门做了「程序意外退出，下次启动补上恢复」）。
DUCK_STORE_KEY = DOMAIN + ".duck"
DUCK_HOLD = 2.5       # 纯停嘴（不补话）时，压住这么久再恢复
# 要出声时也得压一会儿再还：拉云端记录天生慢 1~2 秒，等我们动手时小爱已经
# 说了小半句，而 pause 在 L05C 这类老音箱上是空转（实测那台的状态永远停在
# on，从没出现过 paused）。这时候音量 0 是唯一的遮挡。
#
# 压多久 = **压到小爱把那句回复说完**，按回复字数估（0.22 秒/字，和 say_until 同一套）。
# 记录里的 `t` 是这句对话发生的时间，采集器把它推过来时已经过去 1~2 秒，
# 所以「还要说」= 估的总时长 − 已经过去的时间。
#
# 为什么不再用固定 0.6 秒：实测「没有发现可以操作的洗衣机，先去米家绑定设备吧」
# 20 个字要说 4 秒多，固定 0.8 秒只盖住开头两三个字，后面全漏（用户听到「小爱
# 说全了」）。而音箱是**排队播**的 —— 实测我们的「好的」「关了」本来就排在小爱
# 后面才出声，压久一点并不会让回话更晚，纯粹把它的废话静音掉。
DUCK_MASK = 0.6           # 最少压这么久：短回复（「好的」两个字）这就够
DUCK_MASK_MAX = 2.5       # 最多压这么久：压太久反而错过「我们插话打断它」的窗口
SPEECH_SEC_PER_CHAR = 0.22    # 小爱说话的语速估算（秒/字）
# 记录里那句「小爱什么时候说的」到我们动手之间隔着采集轮询 + 推送，
# 实测 1~7 秒不等（19:13 那次 7 秒）。超过这个数就当它早念完了：
# 再压也盖不着已经过去的声，只会白等。
LATE_GIVE_UP = 12.0
# `volume_set(0)` 是云端命令，实测 2 秒后才在状态里看到 0。计时必须从
# 「真静下来」起算，最多等这么久。
QUIET_WAIT = 2.5
# 「好的」和结果那半句之间至少隔这么久。
# 设备秒回时回查 0 毫秒就命中，两句会挤在一起 ——「好的」说了一半就被「开了」
# 截断，听起来像「好…开了」。0.8 秒实测还是被听成一句「好的，关了」，拉到 1.5 秒。
ACK_GAP = 1.5
# 回查轮询间隔：本地设备通常 0.4~1 秒就上报，一命中立刻开口，
# 别死等满「回查秒数」才说话。
POLL_STEP = 0.4
_ducked = {}          # entity_id -> 原音量（内存镜像，落盘见 _duck_save）

_LOGGER = logging.getLogger(__name__)

SERVICE_SIMULATE = "simulate"

SIMULATE_SCHEMA = vol.Schema({vol.Required("query"): cv.string})

# 同一句话在两台音箱上的 ASR 结果，常差在标点、空白和「吧/啊」这类语气词上
_QUERY_PUNCT = re.compile(r"[\s，,。.、！!？?：:；;~～\"'“”‘’()（）\[\]【】\-—_/]+")
_QUERY_TAILS = ("吧", "啊", "呀", "呢", "嘛", "哦", "喔", "啦")


def _norm_query(text):
    """把一句话压成可比较的形式：去标点空白、去尾部语气词、转小写。

    两台音箱都听到同一句时，rid 是各自生成的，rid 去重拦不住；
    只剩文本比较这一道，而精确比较遇到「打开台灯」和「打开台灯。」就漏了。
    """
    s = _QUERY_PUNCT.sub("", str(text or "")).lower()
    while len(s) > 1 and s.endswith(_QUERY_TAILS):
        s = s[:-1]
    return s


def _pick_entity(hass, entity_ids, device_name):
    """挑出「听到这句话的那台音箱」对应的 media_player。

    两级：
      ① 设置里选过、名字又对得上 → 用选的；
      ② 设置里没有 → 在 HA 里按名字找（采集器采的那台通常已经接进 HA 了，
         只是没在设置里勾——没必要逼用户再勾一遍）。

    都找不到就返回 None —— 宁可不打断、不补句，也别在别的房间突然说话。
    """
    ids = [e for e in (entity_ids or []) if e]
    want = control.norm_name(device_name)
    if not want:
        # 0.3.x 的采集器不报设备名，只有一台时才敢认
        return ids[0] if len(ids) == 1 else None

    # ① 设置里选的
    exact = [e for e in ids if want in control.speaker_keys(hass, e)]
    if len(exact) == 1:
        return exact[0]
    if not exact:
        part = []
        for eid in ids:
            for key in control.speaker_keys(hass, eid):
                if key and (key in want or want in key):
                    part.append((len(key), eid))
        if part:
            part.sort(reverse=True)
            return part[0][1]

    # ② 设置里没选到 → 在 HA 里按名字找
    found = control.find_speaker(hass, device_name)
    if found:
        _note_auto(found, device_name)
        return found

    _warn_unmapped(device_name)
    return None


_AUTO_LOGGED = set()      # 自动配对只提示一次，别每句话刷一遍


def _note_auto(eid, device_name):
    if (device_name, eid) in _AUTO_LOGGED:
        return
    _AUTO_LOGGED.add((device_name, eid))
    _LOGGER.info(
        "音箱「%s」没在设置里勾选，按名字自动配到 %s（停嘴、补句都用它）",
        device_name, eid)


_WARNED = set()      # 同一台没配对的音箱只唠叨一次，别把日志刷满


def _warn_unmapped(device_name):
    """提示一次：这台音箱在 HA 里也找不到对应的 media_player。"""
    if device_name in _WARNED:
        return
    _WARNED.add(device_name)
    _LOGGER.warning(
        "音箱「%s」在 HA 里找不到同名的 media_player：动作照常执行，但不会打断它、"
        "也不会替它补一句（否则就会在别的房间说话）。想让它在 HA 里应声，"
        "先把它接进 HA（能提供 media_player + notify…play_text 的集成），"
        "或在设置里手动选一台。",
        device_name)


def _notify_for(hass, speaker):
    """同一台音箱上的播报实体：按实体注册表里的 device_id 找。

    「先停住」和「替它说一句」本来就是一台音箱上的两件事，没必要让用户配两遍。
    找不到就返回 None —— 那台音箱只停嘴、不补句，动作照常执行。
    """
    if not speaker:
        return None
    try:
        from homeassistant.helpers import entity_registry as er

        reg = er.async_get(hass)
        me = reg.async_get(speaker)
        did = getattr(me, "device_id", None)
        if not did:
            return None
        cands = [e.entity_id for e in reg.entities.values()
                 if e.device_id == did and e.domain == "notify" and not e.disabled_by]
    except Exception as exc:      # noqa: BLE001 —— 注册表结构变了也别耽误执行
        _LOGGER.debug("查同设备的播报实体失败: %s", exc)
        return None
    if not cands:
        return None
    # 只认「播放文本」这一类。同一台音箱的 notify 里还有「播放控制」「执行文本指令」，
    # 把「好的，开了」丢给后者，小爱会当成一句指令去执行，而不是念出来。
    cands = [e for e in cands if "play_text" in e]
    if not cands:
        return None
    cands.sort(key=len)
    return cands[0]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    data = {**entry.data, **entry.options}
    webhook_id = data.get("webhook_id")

    # 版本只取一次：HA 已经把 manifest.json 读进 Integration 对象，比我们自己去
    # 读文件干净（事件循环里做文件 IO 会被 HA 念叨）。
    global _VERSION
    try:
        from homeassistant.loader import async_get_integration

        _VERSION = str(getattr(await async_get_integration(hass, DOMAIN), "version", "") or "")
    except Exception as exc:      # noqa: BLE001 —— 取不到就当没版本，别耽误接管
        _LOGGER.debug("取集成版本失败: %s", exc)

    # 上次「闪避」压了音量、还没还回去就重启了：先把音量还原，
    # 否则那台音箱会一直哑着，用户只会觉得「集成把音箱弄坏了」
    await _duck_restore_leftovers(hass)

    if not webhook_id:
        webhook_id = webhook.async_generate_id()
        hass.config_entries.async_update_entry(entry, data={**entry.data, "webhook_id": webhook_id})

    async def _on_webhook(hass_: HomeAssistant, webhook_id_: str, request) -> None:
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        payload = payload if isinstance(payload, dict) else {}
        hass.async_create_task(
            _run_with_trace(hass, entry, payload, _new_trace(payload, request, entry)))

    try:
        webhook.async_register(hass, DOMAIN, "EchoRosetta", webhook_id, _on_webhook,
                               allowed_methods=["POST"], local_only=True)
    except TypeError:      # 老版本没有 local_only 参数
        webhook.async_register(hass, DOMAIN, "EchoRosetta", webhook_id, _on_webhook)

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
        "webhook_id": webhook_id, "pending": None}

    async def _simulate(call: ServiceCall) -> None:
        await _handle(hass, entry, {"query": call.data.get("query", ""),
                                    "answer": "", "rid": "manual"})

    hass.services.async_register(DOMAIN, SERVICE_SIMULATE, _simulate, schema=SIMULATE_SCHEMA)

    # 用 WARNING 级别：HA 默认只把 warning 以上写进 home-assistant.log，
    # INFO 会看不到，而用户需要这个地址去填采集器。
    # 注意：不要用 hass.config.api.base_url —— 这个属性在 2026.x 已经没有了，
    # 用了会让整个 async_setup_entry 抛异常、集成加载失败。
    _LOGGER.warning(
        "EchoRosetta 已就绪。请把「你的 HA 地址 + %s」填到采集器的 Webhook 输出",
        "/api/webhook/" + webhook_id)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    info = hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
    if info:
        try:
            webhook.async_unregister(hass, info["webhook_id"])
        except Exception:
            pass
    if not hass.data.get(DOMAIN):
        hass.services.async_remove(DOMAIN, SERVICE_SIMULATE)
    # 重载时音量可能正压在 0：还回去，别让「改个设置」把音箱弄哑
    for eid in list(_ducked):
        await _unduck(hass, eid)
    return True


async def _handle(hass: HomeAssistant, entry: ConfigEntry, payload: dict,
                  tr: dict | None = None) -> None:
    opts = {**entry.data, **entry.options}
    query = (payload.get("query") or "").strip()
    if not query:
        return
    if tr is not None:
        tr["query"] = query

    # 多音箱：采集器会带上 device（哪台听到的），用来选对打断/补句的那台
    dev = payload.get("device") if isinstance(payload.get("device"), dict) else {}
    device_name = str(dev.get("name") or "")

    hass.bus.async_fire("echorosetta_heard", {
        "query": query, "answer": payload.get("answer", ""), "rid": payload.get("rid", ""),
        "device": dev,
    })

    if not opts.get(CONF_ENABLED, True):
        if tr is not None:
            tr["why"] = "disabled"
        return

    info = hass.data.setdefault(DOMAIN, {}).setdefault(entry.entry_id, {})
    info["_tr"] = tr        # _act / _execute 直接往里填，省得一路传参数
    info["_opts"] = opts    # 压住小爱的档位在设置里，_hush_and_say 要按台查
    info["_dev_name"] = device_name
    # 「要压多久」靠这两样算：小爱回了多长、这句是几点发生的（见 _mask_len）
    info["_answer"] = str(payload.get("answer") or "")
    info["_heard_at"] = _payload_time(payload.get("t"))

    # 同一台音箱的 rid 才算重复：不同房间各自听到的是两条独立的事件
    rid = (payload.get("rid") or "").strip()
    seen_key = rid
    if rid:
        did = str(dev.get("miot_did") or dev.get("mina_id") or "")
        if did:
            seen_key = did + ":" + rid

    # ② 去重：同一句只处理一次
    # 三个来源：① 小米云常把一句记两条（rid 不同、相隔 1~2 秒）；
    #           ② 多台音箱同时听到同一句（rid 各自生成，rid 去重拦不住）；
    #           ③ 同时跑着多个采集器（本地调试实例 + Docker 容器）会各推一遍。
    # 不去重的后果实测过：说一遍「打开北卧空调」，音箱把「好的，开了」说两遍。
    now = time.time()

    # 记下「谁在报数据」：设置页会把它显示出来，用户才知道该选哪台音箱
    if device_name:
        heard = info.get("heard")
        if not isinstance(heard, dict):
            heard = {}
        heard[device_name] = now
        if len(heard) > 12:
            heard = dict(sorted(heard.items(), key=lambda kv: float(kv[1] or 0))[-12:])
        info["heard"] = heard

    seen = info.get("seen_rids") or {}
    rid_ttl = RID_TTL_RETRY if payload.get("_retry") else RID_TTL
    if seen_key and seen_key in seen and now - seen[seen_key] <= rid_ttl:
        _why(info, "duplicate_rid")
        hass.bus.async_fire("echorosetta_skipped", {
            "query": query, "reason": "duplicate_rid"})
        return
    # 文本去重的判断挪到「确定要接管」之后（见下）：闲聊、没匹配到设备的句子
    # 不该占位 —— 占了位，另一台音箱的同句就会被当成「重复」只剩停嘴，
    # 可它压根不该被打断。
    recent = info.get("recent_queries") or {}
    info["last_query"] = (query, now)      # 保留：调试与老数据兼容用
    if seen_key:
        seen[seen_key] = now
        # 阈值放宽到 200：要留住补推窗口（10 分钟）内的记录，否则重推认不出来
        if len(seen) > 200:
            seen = {k: v for k, v in seen.items() if now - v <= RID_TTL_RETRY}
        info["seen_rids"] = seen

    speaker = _pick_entity(hass, entity_list(opts, CONF_SPEAKERS, CONF_SPEAKER), device_name)
    # 播报实体只从这台音箱自己身上找：一台音箱对应一个 media_player，
    # 它的 play_text 按 device_id 自动配对。配不到就只停嘴、不补句。
    notify = _notify_for(hass, speaker)

    key = _norm_query(query)

    # ⓪ 只喊了一声唤醒词：小爱单独记一条「小爱同学」（答案「嗯，你说」）。
    #    它不接管、也不作废 pending —— 不支持连续对话的音箱要靠它接话。
    if not key or key in WAKE_WORDS:
        return

    candidates = opts.get(CONF_ENTITIES) or []
    aliases = opts.get(CONF_ALIASES)
    if not isinstance(aliases, dict):      # 手改过 entry、或旧配置里不是 dict
        aliases = {}

    # ⓪' 上一条是「要 A，还是 B」，这句可能是选了其中一个。
    #     实测（12-06）：问「要复式滚筒洗衣机，还是洗干一体机」，用户答「洗干」，
    #     我们却拿它当新口令去匹配整张实体表 —— 既没认出是选项，也没认出动作，
    #     于是静默不动。答复里通常没有动作词（就说两个字），动作沿用原话那句。
    pick = info.get("pending_choice")
    if pick:
        if now - float(pick.get("ts") or 0) > CHOICE_TTL:
            info["pending_choice"] = None
            pick = None
        else:
            chosen = control.match_choice(
                hass, query, pick.get("options") or [], aliases)
            if chosen:
                if key in recent and now - recent[key] <= DEDUPE_WINDOW:
                    # 另一台也听到了这句答复：只停嘴，不能执行两遍
                    info["pending_choice"] = None
                    await _hush_and_say(hass, speaker, None, "")
                    return
                info["pending_choice"] = None
                info["pending"] = None
                _remember(info, key, now)
                domain = chosen.split(".", 1)[0]
                verb, value = control.extract_verb(query, domain)
                if not verb:          # 只说了名字 → 动作沿用刚才那句
                    verb, value = control.extract_verb(pick.get("query") or "", domain)
                hass.bus.async_fire("echorosetta_skipped", {
                    "query": query, "entity_id": chosen, "reason": "choice",
                    "options": [n for _, n in (pick.get("options") or [])],
                    "speaker": speaker})
                if not verb:
                    # 原话也只提了设备（「洗衣机」），没说要干什么
                    await _hush_and_say(
                        hass, speaker, notify,
                        "要%s做什么？" % control.display_name(hass, chosen), info)
                    return
                await _act(hass, opts, info, query=pick.get("query") or query,
                           key=key, entity_id=chosen, verb=verb, value=value,
                           speaker=speaker, notify=notify, device=dev)
                return

    # ① 上一条是「确定要启动 X 吗」，这句可能是答复。
    #    三种认法，从稳到松：
    #      · 原话重复（同一台音箱）—— 主路径：小爱的对话记录只收有意图的话，
    #        光说「好的」多半压根不进记录（实测记录里一句「好的」都没有），
    #        但「打开富士洗衣机」一定记；
    #      · 同意词「好的/确定/行」—— 小爱偶尔也记，记了就认；
    #      · 同一台设备、同一个动作再说一遍（换了措辞）—— 见下面匹配之后的判断。
    pend = info.get("pending")
    if pend:
        if now - float(pend.get("ts") or 0) > CONFIRM_TTL:
            info["pending"] = None
            pend = None
        else:
            hit = key in CONFIRM_WORDS
            if not hit and key == pend.get("key"):
                # 只认同台音箱重复：另一台说同一句是「两台都听到了」的回声，
                # 交给下面的去重处理，否则一次口令会被当成两次确认。
                hit = not pend.get("speaker") or speaker == pend.get("speaker")
            if hit:
                info["pending"] = None
                await _run_confirmed(hass, opts, pend, info)
                return
            # 既不像答复、也不是原话 —— 先留着，可能只是「小爱同学」「暂停播放」
            # 这类噪声。真匹配到别的设备时再作废（见下），免得 60 秒后一句
            # 「好的」把洗衣机启动起来。

    # ② 同句去重（拦）：这一句刚被接管过，说明别的音箱也听到了。
    #    动作不再执行、也不补句，但**这一台照样要停嘴**——
    #    这会儿小爱正念着「没有这个设备」，不压住它，两台就一起念。
    #    注意要挡在「处理 pending」之后：第二台说的同句不能当成一次确认。
    if key in recent and now - recent[key] <= DEDUPE_WINDOW:
        # 刚刚是我们在这台音箱上说话（「好的，开了」），别被回声掐掉
        if speaker and speaker == info.get("say_speaker") \
                and now < float(info.get("say_until") or 0):
            return
        await _hush_and_say(hass, speaker, None, "")
        _why(info, "duplicate")
        hass.bus.async_fire("echorosetta_skipped", {
            "query": query, "device": dev, "reason": "duplicate",
            "speaker": speaker, "hushed": bool(speaker)})
        _LOGGER.debug("同句已由别的音箱接管，这台只停嘴：%s / %s", query, device_name or "?")
        return

    if not candidates:
        _why(info, "no_entities")
        return

    # 先认设备、再解析动作：动作的含义依赖设备域
    # （「暖一点」对灯是色温、对空调是温度；「调到 50」对灯是亮度、对空调是温度）
    entity_id, rivals = control.match_entity_ex(hass, query, candidates, aliases)
    if not entity_id:
        if rivals:
            # 有几个一样像（比如「打开洗衣机」，家里两台都叫洗衣机）：
            # 不猜，反问一句，并把这几台记下来等答复。这句话同样算「已被接管」，
            # 另一台音箱只停嘴，否则两台会同时问「是哪个洗衣机」。
            info["pending"] = None      # 换话题了，之前那条待确认作废
            _remember(info, key, now)
            names = [name for _, name in rivals[:3]]
            info["pending_choice"] = {
                "ts": now, "options": list(rivals[:3]), "query": query,
                "speaker": speaker, "notify": notify, "tries": 0,
            }
            await _hush_and_say(hass, speaker, notify, _ask_text(names), info)
            _why(info, "ambiguous")
            hass.bus.async_fire("echorosetta_skipped", {
                "query": query, "device": dev, "reason": "ambiguous",
                "options": names, "speaker": speaker})
            return
        pick = info.get("pending_choice")
        if pick:
            # 刚才问过「要 A，还是 B」，这句两边都不像 → 再问一遍；
            # 问过一遍还听不清就放手，免得用户被反复追问。
            names = [n for _, n in (pick.get("options") or [])]
            tries = int(pick.get("tries") or 0) + 1
            if tries <= CHOICE_TRIES and names:
                pick["tries"] = tries
                info["pending_choice"] = pick
                await _hush_and_say(hass, speaker, notify,
                                    "没听清。" + _ask_text(names), info)
            else:
                info["pending_choice"] = None
                await _hush_and_say(hass, speaker, notify, "没听清，这次先不动。", info)
            _why(info, "choice_unclear")
            hass.bus.async_fire("echorosetta_skipped", {
                "query": query, "reason": "choice_unclear", "speaker": speaker})
            return
        reason, name = _why_missed(hass, query, opts, aliases)
        _why(info, reason, name)
        hass.bus.async_fire("echorosetta_skipped", {"query": query, "reason": reason})
        return

    domain = entity_id.split(".", 1)[0]
    verb, value = control.extract_verb(query, domain)
    if not verb:
        _why(info, "no_verb")
        hass.bus.async_fire("echorosetta_skipped", {
            "query": query, "entity_id": entity_id, "reason": "no_verb"})
        return
    # 说「启动」时目标常常落在「电源」实体上，先换成同设备的「启停」，
    # 否则下面按设备+动作比对会跟 pending 里记的那台对不上，明明是同一次确认又问一遍。
    if verb == control.VERB_START:
        entity_id = _start_target(hass, entity_id, candidates)

    # 同一台设备、同一个动作再说一遍 = 同意执行。
    # 用户听到「要启动吗」之后多半会换个说法重复（「打开富士洗衣机」→
    # 「打开复式洗衣机」），按原话比会漏，按设备+动作比才稳。
    if pend and pend.get("entity_id") == entity_id and verb == pend.get("verb"):
        info["pending"] = None
        await _run_confirmed(hass, opts, pend, info)
        return
    # 认出了别的指令 → 之前那条待确认 / 待挑选都作废，
    # 别让 60 秒后一句「好的」把洗衣机启动起来
    info["pending"] = None
    info["pending_choice"] = None

    await _act(hass, opts, info, query=query, key=key, entity_id=entity_id,
               verb=verb, value=value, speaker=speaker, notify=notify, device=dev)


async def _act(hass: HomeAssistant, opts: dict, info: dict, *, query: str, key: str,
               entity_id: str, verb: str, value, speaker, notify, device=None) -> None:
    """认准了设备和动作之后：米家就放手、要确认就先问，否则打断 + 补句 + 执行 + 回查。"""
    # 米家设备不动：小爱自己会执行，再动就是重复执行
    if entity_id in (opts.get(CONF_MI_ENTITIES) or []):
        _why(info, "mi_device", control.display_name(hass, entity_id))
        hass.bus.async_fire("echorosetta_skipped", {
            "query": query, "entity_id": entity_id, "reason": "mi_device"})
        return

    # 说「启动」时真正要按的是「启停」那个键。名字匹配常常落在「电源」上
    # （用户只说「洗衣机」时默认选电源），只开电源机器并不转，等于没启动。
    if verb == control.VERB_START:
        entity_id = _start_target(hass, entity_id, opts.get(CONF_ENTITIES) or [])

    domain = entity_id.split(".", 1)[0]
    state = hass.states.get(entity_id)
    if state is None:
        hass.bus.async_fire("echorosetta_skipped", {
            "query": query, "entity_id": entity_id, "reason": "entity_missing"})
        return

    planned = control.plan(domain, verb, value, state)
    if not planned:
        hass.bus.async_fire("echorosetta_skipped", {
            "query": query, "entity_id": entity_id, "reason": "unsupported"})
        return

    # 记下「这一句已经被接管」—— 8 秒内再来同句（另一台也听到了）只停嘴。
    # 放在动作之前：两台记录相隔 1~2 秒，先占位才拦得住。
    _remember(info, key or _norm_query(query), time.time())

    # ② 要二次确认的实体（洗衣机启停 / 电源）：先问一句，不动作。
    # 只拦「启动」和「关闭」——「打开」只是通电，跟开灯一样；以前连打开都拦，
    # 问的还是「确定要启动吗」，用户答完机器真开始洗了，跟他说的不是一回事。
    # 例外：机器明明没在洗（待机 / 已关机 / 已结束）时说「关闭」，关它不会打断
    # 任何事，再问一句纯属添乱 —— 直接关。判断不了（读不到运行状态）照旧问。
    ask = _needs_confirm(hass, entity_id, opts) and verb in CONFIRM_VERBS
    if ask and verb == control.VERB_OFF and _is_running(hass, entity_id) is False:
        ask = False
        tr = info.get("_tr")
        if tr is not None:
            tr["idle_off"] = True
    if ask:
        name = control.display_name(hass, entity_id)
        info["pending"] = {"entity_id": entity_id, "ts": time.time(),
                           "speaker": speaker, "notify": notify,
                           "key": key, "verb": verb, "value": value, "query": query,
                           "name": name}
        # 不能说「回一句好的」：小爱的对话记录只收**有意图**的话，纯「好的」
        # 多半根本不记（翻遍记录没一句「好的」），支持连续对话的音箱上它还会
        # 顺着上一句接着答「先去米家绑定设备吧」。让用户再说一遍原话 —— 这句
        # 一定进记录，也一定能被认出来；不支持连续对话的音箱本来也得再喊一声。
        await _hush_and_say(hass, speaker, notify, control.ask_text(verb, name), info)
        tr = info.get("_tr")
        if tr is not None:
            tr["kind"] = "confirm"
        hass.bus.async_fire("echorosetta_skipped", {
            "query": query, "entity_id": entity_id, "reason": "need_confirm"})
        return

    await _execute(hass, opts, info, entity_id=entity_id, verb=verb, value=value,
                   query=query, device=device, speaker=speaker, notify=notify,
                   state=state, planned=planned)


async def _execute(hass: HomeAssistant, opts: dict, info: dict, *, entity_id: str,
                   verb: str, value, query: str, device=None, speaker, notify,
                   state=None, planned=None) -> None:
    """真正下发：按「说干嘛就干嘛」执行 plan 出来的那个服务，不擅自升级动作。

    以前这里写死 `switch.turn_on`：确认完先开电源、2 秒后按启停，不管用户说的是
    「打开」还是「启动」。现在只有「启动」才补开电源（启停键本来就要通电），
    打开就只打开，关闭就只关闭；顺带也支持了确认清单里的 light / climate 等域。
    """
    domain = entity_id.split(".", 1)[0]
    tr = info.get("_tr") if isinstance(info, dict) else None
    if state is None:
        state = hass.states.get(entity_id)
    if state is None:
        _why(info, "entity_missing")
        hass.bus.async_fire("echorosetta_skipped", {
            "query": query, "entity_id": entity_id, "reason": "entity_missing"})
        return
    if planned is None:
        planned = control.plan(domain, verb, value, state)
    if not planned:
        _why(info, "unsupported")
        hass.bus.async_fire("echorosetta_skipped", {
            "query": query, "entity_id": entity_id, "reason": "unsupported"})
        return
    service, extra = planned
    name = control.display_name(hass, entity_id)

    # 0 是「不查」，不能被 `or` 吃成默认值 —— 那样关掉回查的人反而要等 4 秒
    raw = opts.get(CONF_VERIFY)
    delay = float(DEFAULT_VERIFY if raw is None else raw)

    # ① 先打断小爱：压住音量，遮掉它正在说的那半句。
    #    mask 按它这句回复还剩多少字算（长回复能压到 5 秒），
    #    hold 是兜底：万一后面抛异常没人调 _speak，也会自己还回去。
    mask = _mask_len(info)
    _, ducked = await _hush(
        hass, speaker, info, mask=mask,
        hold=(delay + mask + 2.0) if delay > 0 else None)

    # ② 压到小爱说完就还原，先应一声「好的」——用户不用干等回查。
    #    这句播报同时把小爱那句错话顶掉（老音箱 pause 空转，
    #    音量 0 加我们自己的声音是唯一盖得住它的办法）。
    #    查完结果再补一句「开了 / 没动」（见 _finish）。
    if delay > 0:
        if ducked:
            await asyncio.sleep(mask)
        elif speaker:
            await asyncio.sleep(0.2)      # 纯暂停时留一点生效时间
        await _speak(hass, speaker, notify, control.ack_text(), info)
        # 小米云常把同一句报两条，第二条 1~2 秒后才到。这条链路后面还要说
        # 「开了」，不能让那声「只停嘴」把音量压掉、把我们自己闷住。
        if info is not None:
            info["ack_at"] = time.time()
            info["say_until"] = max(float(info.get("say_until") or 0),
                                    time.time() + delay + 1.0)

    # 「启动」启停键之前先把同一台设备的电源打开（洗衣机是电源 + 启停两个开关）。
    # 这是「启动」的前提，不是擅自加戏：只开电源机器不会转。
    pwr = None
    if verb == control.VERB_START:
        pwr = _sibling_power(hass, entity_id, opts.get(CONF_ENTITIES) or [])
        if pwr:
            try:
                await hass.services.async_call(
                    "switch", "turn_on", {"entity_id": pwr}, blocking=True)
                await asyncio.sleep(2)
            except Exception as exc:      # noqa: BLE001
                _LOGGER.error("开电源 %s 失败: %s", pwr, exc)

    svc_domain, svc_name = service.split(".", 1)
    try:
        await hass.services.async_call(
            svc_domain, svc_name, {"entity_id": entity_id, **extra}, blocking=True)
    except Exception as exc:
        _LOGGER.error("调用 %s 失败: %s", service, exc)
        if tr is not None:
            tr["kind"] = "done"
            tr["error"] = str(exc)[:200]
            tr["action"] = {"ok": False, "entity_id": entity_id, "name": name,
                            "service": service, "verb": verb}
        hass.bus.async_fire("echorosetta_action", {
            "query": query, "entity_id": entity_id, "service": service, "error": str(exc)})
        # 失败也得吭声，不然用户以为动了
        await _speak(hass, speaker, notify, control.fail_text(name, "error"), info)
        return

    if tr is not None:
        tr["kind"] = "done"
        tr["action"] = {"ok": True, "entity_id": entity_id, "name": name,
                        "service": service, "verb": verb,
                        "value": value if isinstance(value, (int, float)) else None,
                        "power": pwr}

    hass.bus.async_fire("echorosetta_action", {
        "query": query, "entity_id": entity_id, "service": service,
        "data": extra, "verb": verb, "device": device or {}, "speaker": speaker,
        "power": pwr,
    })

    if delay > 0:
        # 回查 + 补话放到后台：webhook 那头别被拖住（采集器超时是 8 秒，
        # 而这里最多要等 delay 秒）。「好的」已经出口了，这里只说结果那半句。
        hass.async_create_task(
            _finish(hass, entity_id, service, extra, name,
                    control.done_text(domain, verb, value, state),
                    speaker, notify, info, tr, delay))
    else:
        # 没开回查：这条链路就到「已下发」为止。前面没应过声，这里说完整的一句
        await _speak(hass, speaker, notify,
                     control.confirm_text(domain, verb, value, state), info)


async def _wait_result(hass: HomeAssistant, entity_id: str, service: str, extra,
                       delay: float):
    """轮询回查，返回 (ok, why, ms)。ok=None 表示这台判不了（不冤枉设备）。

    按「应该变成什么」判，不是「变没变」：空调本来就开着，说「打开空调」
    状态不会变，按老逻辑会记成「没响应」。轮询是为了快 —— 本地设备 0.4~1 秒
    就有结果，用户听到回应的延迟跟「立刻说好的」差不多，而不是死等满 delay。
    """
    state = hass.states.get(entity_id)
    checks = control.expect(entity_id.split(".", 1)[0], service, extra, state)
    if not checks:
        return None, "no_state", 0
    t0 = time.time()
    while True:
        st = hass.states.get(entity_id)
        if st is not None and control.matches(st, checks):
            return True, "", int((time.time() - t0) * 1000)
        left = delay - (time.time() - t0)
        if left <= 0:
            return False, "timeout", int((time.time() - t0) * 1000)
        await asyncio.sleep(min(POLL_STEP, left))


async def _finish(hass: HomeAssistant, entity_id: str, service: str, extra, name: str,
                  ok_text: str, speaker, notify, info, tr: dict | None,
                  delay: float) -> None:
    """回查完再开口：成了说「好的，开了」，没成说「XX没动」。"""
    ok, why, ms = await _wait_result(hass, entity_id, service, extra, delay)
    state = hass.states.get(entity_id)
    attrs = state.attributes if state is not None else {}
    # 结论先记下（后面补话还要等遮罩窗口，回执不该跟着拖）
    if tr is not None:
        tr["verify"] = {"ok": ok, "ms": ms, "why": why}
    hass.bus.async_fire("echorosetta_verified", {
        "entity_id": entity_id, "service": service, "ok": ok, "why": why,
        "ms": ms, "state": state.state if state is not None else "",
        "attrs": {k: attrs.get(k) for k in ("temperature", "hvac_mode",
                                            "brightness", "percentage")},
    })
    if ok is False:
        _LOGGER.warning("%s 执行 %s 后 %.1f 秒没变成期望状态（%s），可能设备没响应",
                        entity_id, service, delay, why)

    # 「好的」刚出口，别立刻把它截断 —— 至少让它说完再补结果。
    # 设备秒回时回查 0 毫秒就命中，不等这一下两句会挤成「好…开了」。
    ack_at = float((info or {}).get("ack_at") or 0)
    if ack_at:
        gap = ACK_GAP - (time.time() - ack_at)
        if gap > 0:
            await asyncio.sleep(gap)

    # 音量在说「好的」那会儿已经还过了，这里只补结果那半句
    await _speak(hass, speaker, notify,
                 ok_text if ok is not False else control.fail_text(name), info)

    # 回查结果到了再回传一次：采集器按 rid 覆盖，界面上「结果」那步就从
    # 「已下发」变成「有反应 / 没动 / 判不了」。
    if tr is not None:
        entry = tr.get("_entry")
        if entry is not None:
            await _trace_post(hass, entry, tr)


def _new_trace(payload, request=None, entry=None):
    """一条口令的执行链路。边执行边往里填，最后整个 POST 回采集器。"""
    dev = payload.get("device") if isinstance(payload.get("device"), dict) else {}
    return {
        "rid": str(payload.get("rid") or ""),
        "query": str(payload.get("query") or ""),
        "device": str(dev.get("name") or ""),
        "at": int(time.time()),
        "agent": _VERSION,   # 集成版本，采集器「关于」页靠它提示去 HA 升级
        "hush": None,      # 有没有打断小爱、补了什么话
        "action": None,    # 动了哪个实体、什么动作
        "verify": None,    # 回查结果
        "why": "",         # 没接管时的原因
        "why_name": "",    # 没接管时提到的那台设备（「未纳入接管」要说名字）
        "kind": "",        # confirm = 问了在等答复，done = 执行了
        "_urls": _trace_seeds(request, payload),
        "_entry": entry,
    }


def _remote_ip(request):
    rem = str(getattr(request, "remote", "") or "")
    if not rem:
        return ""
    ip = rem.rsplit(":", 1)[0].strip("[]")
    try:
        ipaddress.ip_address(ip)
    except ValueError:
        return ""
    return ip


def _clean_base(url):
    """采集器自报的地址：只留「协议 + 主机 + 端口」，路径统一补。"""
    u = str(url or "").strip()
    if not u:
        return ""
    if "://" not in u:
        u = "http://" + u
    try:
        p = urllib.parse.urlsplit(u)
    except ValueError:
        return ""
    if p.scheme not in ("http", "https") or not p.hostname:
        return ""
    if p.username or p.password:          # 地址里不该带账号密码
        return ""
    netloc = p.hostname if not p.port else "%s:%d" % (p.hostname, p.port)
    return "%s://%s" % (p.scheme, netloc)


def _trace_seeds(request, payload=None):
    """回执往哪儿发：采集器自己报上来的地址，不再靠猜。

    采集器每次推 webhook 都会带一个 `_collector`：自己的监听端口，加上它算出来的
    几个候选地址。来源 IP + 那个端口就是最准的一个（跨容器、宿主机端口映射都对得上），
    所以排第一；其余按它给的顺序依次试 —— 这些是它报的，不是我们猜的。

    老版本采集器不带这个字段，退回原来的做法：来源 IP + 两个标准端口。
    """
    meta = payload.get("_collector") if isinstance(payload, dict) else None
    meta = meta if isinstance(meta, dict) else {}
    rem = _remote_ip(request)

    bases = []
    try:
        port = int(meta.get("port") or 0)
    except (TypeError, ValueError):
        port = 0
    if rem and 0 < port < 65536:
        bases.append("http://%s:%d" % (rem, port))
    for u in list(meta.get("urls") or [])[:4]:
        c = _clean_base(u)
        if c and c not in bases:
            bases.append(c)

    if not bases and rem:
        try:
            addr = ipaddress.ip_address(rem)
        except ValueError:
            return []
        if not (addr.is_private or addr.is_loopback):
            return []
        bases = ["http://%s:%d" % (rem, p) for p in TRACE_PORTS]

    return [b + TRACE_PATH for b in bases]


def _why_missed(hass, query, opts, aliases):
    """接管清单里没认出来时，再往全屋找一遍，给个说得清的分类。

    以前这里只有一句「没听出说的是哪台设备」，可实际上绝大多数说法是：
    「播放下一首」这种本来就该小爱干的、那台灯是米家的、设备在只是没勾进
    接管清单。三种都不该显示成「没听出设备」—— 用户分不清是漏配了还是
    本来就不该管。

    返回 `(原因, 设备名)`；设备名只对「未纳入接管 / 米家」有意义。

    判定顺序：先在全屋找设备，再看像不像放歌。反过来的话「暂停洗衣机」
    会被「暂停」带成播放类——播放词里「暂停/播放/音量」都很短，很容易
    蹭到家电口令上。只认一件事：**命中播放设备**才叫播放类。
    """
    cands = set(opts.get(CONF_ENTITIES) or [])
    eid, rivals = None, []
    try:
        others = [e for e in control.controllable_entities(hass) if e not in cands]
        eid, rivals = control.match_entity_ex(hass, query, others, aliases)
    except Exception as exc:      # noqa: BLE001 —— 分类失败也要继续，不能拦住采集
        _LOGGER.debug("全屋再匹配一次失败：%s", exc)
    if not eid and rivals:
        eid = rivals[0][0]        # 有几台像也没关系：反正没接管，报个名字就够

    media = control.looks_media(query)
    if eid:
        name = control.display_name(hass, eid)
        # 命中的是音箱/电视这类播放设备 → 放歌归它，小爱自己会干
        if media and eid.startswith("media_player."):
            return "media", ""
        if control.is_mi_entity(hass, eid):
            return "mi_device", name
        return "not_included", name
    if media:
        return "media", ""
    if control.has_action(query):
        return "no_device", ""
    return "chat", ""


def _why(info, reason, name=""):
    """记下「为什么没接管」，界面上就不用瞎猜。"""
    tr = info.get("_tr") if isinstance(info, dict) else None
    if tr is not None:
        tr["why"] = reason
        if name:
            tr["why_name"] = str(name)


async def _trace_post(hass: HomeAssistant, entry: ConfigEntry, tr) -> None:
    """把链路回传给采集器。失败只记 debug —— 回执不是主线，不能影响执行。"""
    if not tr or not tr.get("rid") or entry is None:
        return
    opts = {**entry.data, **entry.options}
    body = {k: v for k, v in tr.items() if not k.startswith("_")}
    body["at"] = int(time.time())

    base = str(opts.get(CONF_TRACE) or "").strip()
    info = hass.data.setdefault(DOMAIN, {}).setdefault(entry.entry_id, {})
    if base:
        if "://" not in base:
            base = "http://" + base
        base = base.rstrip("/")
        urls = [base if base.endswith(TRACE_PATH) else base + TRACE_PATH]
    else:
        if info.get("trace_url") == "":
            # 上一轮把候选地址都试遍了，一个都不通。先歇一会儿再来，
            # 否则每条指令都要白等两个 2 秒超时；采集器起回来也能自动接上。
            if time.time() < float(info.get("trace_retry_at") or 0):
                return
        cached = str(info.get("trace_url") or "")
        urls = [cached] if cached else []
        # 采集器自报的地址都带上。缓存的那个可能因为换了 IP / 重装了容器失效，
        # 这一轮顺手把其他的试一遍，成功就换过去，不用等重启 HA。
        for u in (tr.get("_urls") or []):
            if u and u not in urls:
                urls.append(u)

    session = async_get_clientsession(hass)
    for url in urls:
        try:
            async with session.post(url, json=body,
                                    timeout=aiohttp.ClientTimeout(total=TRACE_TIMEOUT)) as resp:
                if resp.status < 400:
                    if info.get("trace_url") != url:
                        info["trace_url"] = url
                        info.pop("trace_retry_at", None)
                        # 和「已就绪」一样用 WARNING：HA 默认只把 warning 以上写进日志，
                        # INFO 在这里是看不见的，而用户需要知道回执到底通没通
                        _LOGGER.warning("执行回执已接上采集器：%s", url)
                    return
                _LOGGER.debug("回执被拒 %s -> HTTP %s", url, resp.status)
        except Exception as exc:      # noqa: BLE001 —— 采集器没开/没配置都算正常
            _LOGGER.debug("回执发送失败 %s: %s", url, exc)
    if not base and urls:
        # 候选地址都试过、都不通：记成空先歇一会儿（TRACE_RETRY 后再试），
        # 别让每条指令都白等超时。urls 为空（simulate / 手动触发时没有来源地址）
        # 不记 —— 这不是「试过不通」，记了之后真 webhook 来了也不会再去试。
        info["trace_url"] = ""
        info["trace_retry_at"] = time.time() + TRACE_RETRY
        _LOGGER.warning("没找到采集器的回执地址（试过 %s）—— 采集器界面会少显示执行结果；"
                        "如果它换了网络，%d 秒后会自动再试，也可以在集成设置里填「采集器地址」",
                        urls, TRACE_RETRY)


async def _run_with_trace(hass: HomeAssistant, entry: ConfigEntry, payload: dict, tr: dict) -> None:
    """跑一条口令，跑完不管怎么结束都把链路回传。

    包在 finally 里是为了覆盖那些「认出来了但不动」的分支（米家设备、没认出
    设备、问了在等答复……）—— 这些恰恰是用户最想知道原因的，只回执行成功
    的那几条，界面上就只剩「没有回传」。
    """
    try:
        await _handle(hass, entry, payload, tr)
    finally:
        await _trace_post(hass, entry, tr)


def _remember(info, key, now):
    """记下「这一句已被接管」，另一台音箱 8 秒内说同一句就只停嘴。"""
    if not key:
        return
    recent = dict(info.get("recent_queries") or {})
    recent[key] = now
    if len(recent) > 20:      # 顺手清掉过期的，避免无限增长
        recent = {k: v for k, v in recent.items() if now - v <= DEDUPE_WINDOW}
    info["recent_queries"] = recent


def _ask_text(names):
    """「有几个一样像」时反问的那句话。

    末尾那句「说名字就行」是给用户指路的：问的是哪一台，答名字最自然；
    用户以前答「好的」时我们压根听不到（对话记录只收有意图的话）。
    """
    names = [n for n in names if n]
    if len(names) == 1:
        return "是要%s吗？" % names[0]
    if len(names) == 2:
        return "要%s，还是%s？说名字就行。" % (names[0], names[1])
    if names:
        return "是%s，还是%s？说名字就行。" % ("、".join(names[:-1]), names[-1])
    return ""


def _duck_store(hass):
    """压音量状态的落盘句柄（按 hass 存，测试里换 hass 不会串）。"""
    holder = hass.data.setdefault(DOMAIN + "_duck", {})
    store = holder.get("store")
    if store is None:
        store = Store(hass, 1, DUCK_STORE_KEY)
        holder["store"] = store
    return store


async def _duck_save(hass):
    try:
        await _duck_store(hass).async_save(dict(_ducked))
    except Exception as exc:      # noqa: BLE001 —— 存不下最多是重启后音量回不来
        _LOGGER.debug("保存压音量状态失败: %s", exc)


async def _duck_restore_leftovers(hass):
    """启动时把上次没恢复的音量还回去。

    只在「现在还是 0」时才动：用户自己把音量调到 0 是另一回事，别擅自改。
    """
    try:
        data = await _duck_store(hass).async_load()
    except Exception as exc:      # noqa: BLE001
        _LOGGER.debug("读压音量状态失败: %s", exc)
        return 0
    if not isinstance(data, dict) or not data:
        return 0
    n = 0
    for eid, vol in data.items():
        try:
            level = float(vol)
        except (TypeError, ValueError):
            continue
        state = hass.states.get(str(eid))
        cur = (state.attributes or {}).get("volume_level") if state is not None else None
        if not isinstance(cur, (int, float)) or float(cur) > 0.01:
            continue
        try:
            await hass.services.async_call(
                "media_player", "volume_set",
                {"entity_id": str(eid), "volume_level": level}, blocking=True)
            n += 1
            _LOGGER.warning("上次压音量没来得及恢复，已把 %s 的音量还原到 %.2f", eid, level)
        except Exception as exc:      # noqa: BLE001
            _LOGGER.debug("还原 %s 音量失败: %s", eid, exc)
    _ducked.clear()
    await _duck_save(hass)
    return n


async def _duck(hass, speaker):
    """把音量压到 0。返回 True 表示压住了；拿不到当前音量就返回 False。"""
    state = hass.states.get(speaker)
    vol = (state.attributes or {}).get("volume_level") if state is not None else None
    if not isinstance(vol, (int, float)):
        # 没有音量属性（老固件 / 非 media_player）：退回「只暂停」
        return False
    if float(vol) <= 0.01:
        # 已经是 0：上一轮压的还没还回来 → 仍然算压住（别报「没压」，那会让调用方
        # 跳过遮罩、直接开口）；原值也不该被覆盖成 0，_ducked 里那份留着。
        # 不是我们压的（用户自己静音）就只能算没压。
        return speaker in _ducked
    _ducked[speaker] = float(vol)
    await _duck_save(hass)
    try:
        await hass.services.async_call(
            "media_player", "volume_set",
            {"entity_id": speaker, "volume_level": 0}, blocking=True)
    except Exception as exc:      # noqa: BLE001
        _ducked.pop(speaker, None)
        await _duck_save(hass)
        _LOGGER.debug("压低音量失败（%s）: %s", speaker, exc)
        return False
    return True


async def _await_quiet(hass, speaker, timeout=QUIET_WAIT):
    """等音量**真的**归零，再往下走。

    `volume_set` 是云端命令：调用返回 ≠ 设备已经静音。实测 19:31 那轮 19:31:05
    才在状态里看到 0，而 19:31:08 就把音量还了 —— 也就是说算着 5.4 秒的遮罩，
    实际只盖了 3.2 秒，小爱那句 22 个字的废话尾巴正好露在音量恢复之后。
    计时必须从「真静下来」起算，否则每轮都白丢一次云端往返。
    """
    st = hass.states.get(speaker)
    vol = (st.attributes or {}).get("volume_level") if st is not None else None
    if not isinstance(vol, (int, float)):
        return False          # 拿不到状态就别等（测试桩、非 media_player）
    end = time.time() + timeout
    while float(vol) > 0.01 and time.time() < end:
        await asyncio.sleep(0.1)
        st = hass.states.get(speaker)
        vol = (st.attributes or {}).get("volume_level") if st is not None else None
        if not isinstance(vol, (int, float)):
            return False
    return float(vol) <= 0.01


async def _unduck(hass, speaker):
    """把音量还回去。没压过就什么都不做（幂等）。"""
    vol = _ducked.pop(speaker, None)
    if vol is None:
        return
    await _duck_save(hass)
    try:
        await hass.services.async_call(
            "media_player", "volume_set",
            {"entity_id": speaker, "volume_level": vol}, blocking=True)
    except Exception as exc:      # noqa: BLE001
        _LOGGER.warning("恢复音量失败（%s）: %s", speaker, exc)


def _schedule_unduck(hass, speaker, delay=DUCK_HOLD):
    """纯停嘴时延迟恢复：小爱多半还在说，压一会儿再还回去。"""
    loop = getattr(hass, "loop", None)
    create = getattr(hass, "async_create_task", None)
    if loop is None or create is None:
        return False

    def _fire():
        create(_unduck(hass, speaker))

    try:
        loop.call_later(delay, _fire)
        return True
    except Exception as exc:      # noqa: BLE001
        _LOGGER.debug("排恢复音量失败: %s", exc)
        return False


def _hush_mode(hass, speaker, info=None):
    """这台音箱该用哪一档：先看单独指定的，再看默认。

    单独指定的 key 可以是实体 ID，也可以是采集器报上来的音箱名
    （「北卧音箱」）—— 后者才是用户在设置页里看得见的名字。
    """
    opts = (info or {}).get("_opts") or {}
    modes = opts.get(CONF_HUSH)
    if isinstance(modes, dict) and modes:
        keys = [str(speaker or "")]
        state = hass.states.get(speaker) if speaker else None
        if state is not None:
            fname = (state.attributes or {}).get("friendly_name")
            if fname:
                keys.append(str(fname))
        dev = (info or {}).get("_dev_name")
        if dev:
            keys.append(str(dev))
        keys = [k for k in keys if k]
        for key in keys:
            if key in modes:
                return norm_hush(modes[key])
        # 名字对不上整串时退一步：HA 里的名字常是「北卧音箱 音箱」，用户只会写「北卧音箱」
        for key in keys:
            for name, mode in modes.items():
                name = str(name or "")
                if len(name) >= 2 and (name in key or key in name):
                    return norm_hush(mode)
    return norm_hush(opts.get(CONF_HUSH_DEFAULT))


def _payload_time(t) -> float:
    """记录里的本地时间（2026-12-10T18:49:30）→ 时间戳；解析不了返回 0。"""
    try:
        return time.mktime(time.strptime(str(t), "%Y-%m-%dT%H:%M:%S"))
    except Exception:      # noqa: BLE001 —— 老采集器不带 t，退回最小遮罩就行
        return 0.0


def _is_talking(hass, speaker) -> bool:
    """这台音箱此刻是不是正在出声（state == playing）。

    小爱的对话回复会把它推到 playing，说完回落 on/unknown。拿这个当「还在说」
    的信号比按字数推靠谱：记录时间跟实际播报对不上（实测同一天里，19:30 那次
    记录和开口同一秒，19:44 那次设备 19:44:20 就变 on 了、记录 19:44:26 才写）。
    它已经不在说的时候还压 5 秒，只是让用户白等。
    """
    try:
        st = hass.states.get(speaker)
    except Exception:      # noqa: BLE001
        return False
    return st is not None and str(getattr(st, "state", "")) == "playing"


def _mask_len(info) -> float:
    """这一轮要把音量压多久：按小爱那句回复的**整句**时长算，不扣「已经过去多久」。

    为什么不能扣：`t` 是记录时间，到我们动手之间隔着采集轮询 + 推送，实测
    1~7 秒不等，而小爱的**播报**并不跟着这段延迟走 —— 19:13:37 的记录，19:13:44
    才动手（差 7 秒），用户听到的却是「只漏了开头两个字」，说明那一刻它才刚开口。
    按「记录时间到现在」扣减，晚到 7 秒就直接回落到 0.6 —— 等于没压，整句全听见。

    实在到得太晚（超过 LATE_GIVE_UP）才放弃：那时它早念完了，压住只是白等。
    """
    ans = str((info or {}).get("_answer") or "")
    if not ans:
        return DUCK_MASK
    heard_at = float((info or {}).get("_heard_at") or 0)
    if heard_at and time.time() - heard_at > LATE_GIVE_UP:
        return DUCK_MASK
    full = SPEECH_SEC_PER_CHAR * len(ans) + 0.3
    return min(DUCK_MASK_MAX, max(DUCK_MASK, full))


async def _hush(hass: HomeAssistant, speaker, info: dict | None = None,
                hold: float | None = None, mask: float | None = None):
    """打断小爱：按这台音箱的档位压音量 / 暂停。返回 (mode, ducked)。

    和 `_hush_and_say` 的区别是**不说话、也不立刻还音量** —— 走「先做后说」的
    执行路径要用它：命令发出去、回查完，才轮到开口（见 `_speak`）。中间这段
    正好把小爱那句错话整句盖住。

    音量一定会还：hold 秒后兜底还原（默认 DUCK_HOLD）。调用方提前 `_speak`
    就还掉了，定时器到点是空操作（`_unduck` 幂等）。
    """
    if not speaker or str(speaker).startswith("notify."):
        _trace_hush(info, None, False, speaker)
        return None, False
    talking = _is_talking(hass, speaker)     # 压之前它是不是正在出声（回执里留证）
    mode = _hush_mode(hass, speaker, info)

    async def _pause():
        try:
            await hass.services.async_call(
                "media_player", "media_pause", {"entity_id": speaker}, blocking=True)
        except Exception as exc:      # noqa: BLE001
            _LOGGER.debug("暂停音箱失败: %s", exc)

    # 两个云命令并发发出去：先压音量、再暂停，串行会白白多等一个往返
    jobs = [_pause()]
    if mode == HUSH_DUCK:
        jobs.insert(0, _duck(hass, speaker))
    results = await asyncio.gather(*jobs, return_exceptions=True)
    ducked = mode == HUSH_DUCK and results[0] is True   # 异常对象也是真值，必须比 is True

    if ducked:
        # 等它真的静下来再开始计时 —— volume_set 是云端往返，调用返回时设备
        # 可能还没静音。不等的话 sleep(mask) 实际少盖一个往返（实测 2 秒）。
        await _await_quiet(hass, speaker)
        # 兜底定时器必须比「压多久」更晚：不然压到一半自己把音量还了，
        # 小爱接着响，我们的话还没出口
        delay = float(hold) if hold is not None else max(
            DUCK_HOLD, (mask or 0) + 0.5)
        if not _schedule_unduck(hass, speaker, delay):
            await _unduck(hass, speaker)
    _trace_hush(info, mode, ducked, speaker, mask, talking)
    return mode, ducked


async def _speak(hass: HomeAssistant, speaker, notify, text: str,
                 info: dict | None = None) -> None:
    """把音量还回去，再开口。text 为空就只还原。

    顺序不能反：压着的时候这台音箱是哑的，先说话等于白说；
    还早了小爱又接着往下说。所以「还音量」和「开口」紧挨着做。
    """
    if speaker and not str(speaker).startswith("notify."):
        await _unduck(hass, speaker)      # 幂等：没压过就是空操作
    if not (notify and text):
        return
    try:
        await hass.services.async_call(
            "notify", "send_message", {"entity_id": notify, "message": text}, blocking=True)
        if info is not None:
            info["say_speaker"] = speaker
            # 只说「好的」时保护窗口只有 0.8 秒，而重复记录 1~2 秒后才到。
            # 取最大值，别把 _execute 里为整条链路预留的窗口缩短回去。
            info["say_until"] = max(
                float(info.get("say_until") or 0),
                time.time() + min(6.0, 0.4 + SPEECH_SEC_PER_CHAR * len(text)))
    except Exception as exc:
        # 说出来才算说过：以前这里只记 debug、回执照样写「已说」，
        # 真丢了一句时界面和日志都看不出来（实测排查了半天才发现）
        _LOGGER.warning("补话失败（%s）：%s", text, exc)
        return
    _trace_said(info, text)


def _trace_hush(info, mode, ducked, speaker, mask=None, talking=None) -> None:
    """回执第三步：压没压住、用的哪档、压了多久。只记第一次，别被后面的「只停嘴」盖掉。"""
    if info is None:
        return
    tr = info.get("_tr")
    if tr is None or tr.get("hush"):
        return
    tr["hush"] = {"ok": bool(speaker), "text": "", "quiet": not speaker,
                  "mode": mode or "", "duck": bool(ducked),
                  "mask": round(float(mask), 1) if mask else 0,
                  "talking": bool(talking) if talking is not None else None,
                  "why": "" if speaker else "没配上这台音箱，只执行、不吭声"}


def _trace_said(info, text) -> None:
    """把「说了什么」补进回执。

    「先做后说」会分两次开口（「好的」→「开了」），两段都留着，
    状态页才看得出中间那句应声有没有真的发出去。
    """
    if info is None or not text:
        return
    tr = info.get("_tr")
    if tr is None:
        return
    h = tr.get("hush")
    if h is None:
        tr["hush"] = {"ok": True, "text": text, "quiet": False,
                      "mode": "", "duck": False, "why": ""}
        return
    old = str(h.get("text") or "")
    if text not in old.split(" · "):
        h["text"] = (old + " · " + text) if old else text
    h["quiet"] = False


async def _hush_and_say(hass: HomeAssistant, speaker, notify, text: str,
                        info: dict | None = None) -> None:
    """打断小爱，然后立刻补一句 —— 给「必须马上出声」的场合用。

    反问（要 A 还是 B）、二次确认（确定要启动吗）、没听清、只停嘴都走这里：
    这些话本身就是这一轮的回应，没有「等结果」这回事。

    执行路径**不要**用它 —— 那里要先下发、回查，再用 `_speak` 说结果，
    免得先报「好的，开了」、四秒后又说「没响应」。

    压住小爱有两种做法（按音箱选，见 const.HUSH_*）：
      · 温和：只 media_pause。L17A 这类能正常暂停的够用；
      · 闪避：先把音量压到 0，再暂停；补话前把音量还回去。
        拉云端记录天生比小爱慢 1~2 秒，等我们动手时它已经在说了，
        而 pause 在 L05C 这类老音箱上是空转（状态永远停在 on）。
        音量归零能把「打断生效前的那一小段」直接遮掉。
    """
    mask = _mask_len(info)
    mode, ducked = await _hush(hass, speaker, info, mask=mask)
    if text:
        if ducked:
            # 压够再还：一压就还（实测只有 60 毫秒）等于没压，还原那一刻
            # 小爱接着往下说，用户听到的还是半句。
            await asyncio.sleep(mask)
        else:
            await asyncio.sleep(0.2)      # 纯暂停时留一点生效时间
        await _speak(hass, speaker, notify, text, info)


def _device_entities(hass, entity_id):
    """同一台设备上的所有实体（任何域，含没加进接管清单的）。

    「电源」「启停」是洗衣机这台设备的两个开关，运行状态是它的一个 sensor ——
    说「启动」要按启停键、判断「在不在洗」要看运行状态，都得以设备为单位找。
    """
    from homeassistant.helpers import entity_registry as er

    try:
        reg = er.async_get(hass)
        me = reg.async_get(entity_id)
        did = getattr(me, "device_id", None)
        if not did:
            return []
        return [e.entity_id for e in reg.entities.values()
                if e.device_id == did and not e.disabled_by]
    except Exception as exc:      # noqa: BLE001 —— 注册表结构变了也别耽误执行
        _LOGGER.debug("查同设备实体失败: %s", exc)
        return []


def _device_switches(hass, entity_id):
    """同一台设备上的所有 switch。"""
    return [e for e in _device_entities(hass, entity_id) if e.startswith("switch.")]


def _is_running(hass, entity_id):
    """这台机器现在在不在洗。返回 True / False / None（None = 判断不了）。

    只看两个旁证，都在同一台设备上：
      · `运行状态` 这类 sensor（美的 running_status：off/standby/start/pause/…）
      · `启停` 开关（美的 control_status，运行中为 on）

    只有**明确**是待机 / 已关机 / 已结束时才返回 False（表示可以免掉那次确认）；
    正在洗、暂停、预约、故障、读不到，一律 True / None，调用方照旧问一句 ——
    宁可多问，也别把正在洗的衣服默默关掉。
    """
    seen_sensor = False
    verdicts = []         # 每个「运行状态」sensor 的说法：True/False/None（读不到）
    switch_on = None      # 启停开关怎么说
    for ent in _device_entities(hass, entity_id):
        dom = ent.split(".", 1)[0]
        if dom not in ("sensor", "switch"):
            continue
        name = _raw_name(hass, ent)
        is_sensor = dom == "sensor" and "运行状态" in name
        is_switch = dom == "switch" and "启停" in name
        if not (is_sensor or is_switch):
            continue
        state = hass.states.get(ent)
        val = str(getattr(state, "state", "") or "").strip().lower()
        if not val or val in ("unknown", "unavailable"):
            if is_sensor:
                seen_sensor = True
                verdicts.append(None)
            continue
        if is_sensor:
            seen_sensor = True
            # 读得到、又不是待机/已关/已结束 → 当它在洗（start / pause / delay /
            # fault 都算），关它可能丢一缸水，得问
            verdicts.append(val not in IDLE_STATES)
        elif val in ("on", "off"):
            switch_on = val == "on"
    if seen_sensor:
        # 有「运行状态」就以它为准。它读不到时回 None（说不准）——
        # 别拿启停去猜：设备掉线时启停常常还留着旧值，猜错就默默关掉一缸水。
        if any(v is True for v in verdicts):
            return True       # 双筒机器：只要有一个筒在洗就算在洗
        if any(v is None for v in verdicts):
            return None
        if switch_on:
            return True       # 两个说法打架 → 当在洗，多问一句总没错
        return False
    return switch_on


def _raw_name(hass, entity_id):
    """原始实体名。control.display_name 会把「启停」「电源」当尾巴削掉，比不了角色。"""
    state = hass.states.get(entity_id)
    name = str((state.attributes.get("friendly_name") if state else "") or "")
    if name:
        return name
    try:      # 状态对象没有名字（刚起来 / 某些集成不给 friendly_name）时退回注册表
        from homeassistant.helpers import entity_registry as er

        ent = er.async_get(hass).async_get(entity_id)
        return str(getattr(ent, "original_name", "") or "")
    except Exception:      # noqa: BLE001
        return ""


def _sibling_power(hass, entity_id, candidates=None):
    """同一台设备上的「电源」开关（洗衣机是电源 + 启停两个开关）。"""
    for cand in _device_switches(hass, entity_id):
        if cand == entity_id:
            continue
        if "电源" in _raw_name(hass, cand):
            return cand
    return None


def _start_target(hass, entity_id, candidates=None):
    """说「启动」时该按的实体：同一台设备上的「启停」开关。

    用户只说「洗衣机」时，名字匹配默认落到「电源」上（它是这台设备的主实体），
    可只开电源机器不会转 —— 用户说的「启动」就落空了。启停键找不到就照原样，
    插座、电热毯这种只有一个开关的设备本来就没有启停键。
    """
    if not str(entity_id).startswith("switch."):
        return entity_id
    if "启停" in _raw_name(hass, entity_id):
        return entity_id
    for cand in _device_switches(hass, entity_id):
        if cand != entity_id and "启停" in _raw_name(hass, cand):
            return cand
    return entity_id


def _needs_confirm(hass, entity_id, opts):
    """要确认吗：这个实体，或同一台设备上的任一实体，在确认清单里。

    清单里通常填的是「电源」，而「启动」落在「启停」上 —— 只按实体比会漏。
    """
    ids = opts.get(CONF_CONFIRM) or []
    if entity_id in ids:
        return True
    if not str(entity_id).startswith("switch."):
        return False          # 只有开关才有「电源/启停」这种同设备双实体
    mine = set(_device_switches(hass, entity_id))
    return any(c in mine for c in ids)


async def _run_confirmed(hass: HomeAssistant, opts: dict, pend: dict,
                         info: dict | None = None) -> None:
    """确认后执行 —— 就是按当初那句说的做，动作、参数都沿用 pending 里存的。

    打断/补句沿用「当初问这句的那台音箱」，别因为 60 秒内换了房间就改到别处说。
    「启动」才补开电源（启停键本来就要通电），「关闭」就只关闭。
    """
    await _execute(hass, opts, info or {}, entity_id=pend["entity_id"],
                   verb=pend.get("verb") or control.VERB_ON,
                   value=pend.get("value"), query=pend.get("query") or "(二次确认)",
                   speaker=pend.get("speaker"), notify=pend.get("notify"))
