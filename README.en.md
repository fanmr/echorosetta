<p align="center">
  <img src="docs/logo.svg" width="112" alt="EchoRosetta">
</p>

<h1 align="center">EchoRosetta</h1>

<p align="center">
  Every sentence your Xiaomi speaker hears can become a command.<br>
  <sub><a href="README.md">中文</a> · English</sub>
</p>

<p align="center">
  <img alt="version" src="https://img.shields.io/badge/version-0.6.0-blue">
  <img alt="license" src="https://img.shields.io/badge/license-MIT-green">
  <img alt="python" src="https://img.shields.io/badge/python-3.12-3776AB?logo=python&logoColor=white">
  <img alt="deps" src="https://img.shields.io/badge/dependencies-0-brightgreen">
  <img alt="platform" src="https://img.shields.io/badge/arch-amd64%20%7C%20arm64-lightgrey">
</p>

<p align="center">
  <a href="#quick-start">Quick start</a> ·
  <a href="#output">Output</a> ·
  <a href="#home-assistant-integration-optional">HA integration</a> ·
  <a href="#faq">FAQ</a>
</p>

---

**Echo** is what a speaker hears back. **Rosetta** is the stone that let people read a lost
language again. This project does the same thing: a Xiaomi speaker never tells you what it
heard, but it leaves the conversation in the cloud — EchoRosetta pulls those records down and
hands them to you as JSONL or a webhook. Going one step further, it can route those sentences
back into your home: a phrase that used to control only Mi Home devices can now control
anything in Home Assistant — lights, switches, scripts, third-party devices.

> [!WARNING]
> This uses **undocumented Xiaomi endpoints** (Mina / the Xiaoai backend). There is no
> documentation, it can change without notice, and frequent polling may trigger rate limits.
> Evaluate the risk yourself and do not build anything critical on top of it.

## What it does

| | |
| -------- | ------------------------------------ |
| **QR login** | Scan with the Mi Home app; no password ever touches this project. Tokens that expire are reported so you can log in again |
| **Pick speakers** | Lists every Xiaoai device on the account; tick as many as you like (**concurrent collection**) |
| **Live collection** | 1 second polling by default, day and night, at that pace |
| **Two outputs** | Local JSONL files and/or POST to any webhook, both at once |
| **Web UI** | Login, speakers, polling, outputs, logs, version upgrade |
| **Auto-renewal** | passToken → serviceToken, every 4 hours |
| **Optional takeover** | Companion Home Assistant integration lets HA control what Xiaoai cannot |

Zero third-party dependencies: the collector uses only the Python standard library, the image
is based on `python:3.12-alpine`, and nothing is installed at build time. Runs on arm64
(Synology / fnOS / Raspberry Pi) and x86 alike.

## The UI

<p align="center">
  <img src="docs/images/ui-desktop.webp" width="640" alt="Desktop status page">
  <img src="docs/images/ui-mobile.webp" width="196" alt="Mobile status page">
</p>

The status page keeps three numbers — sentences heard today, sentences pushed, how often each
speaker is polled — and below them the **whole chain** of the last conversation: what was heard
→ how Xiaoai replied → did EchoRosetta interrupt and say something → which device moved and
what it did → did the device respond. The speaker name and time sit on the right of each
"heard" step, so with several speakers talking in turn you can tell at a glance which one said
it and when.

The last three steps happen inside Home Assistant. They are shown here because the integration
POSTs a receipt back to the collector after executing. No address needs configuring: every
webhook push carries the collector's port and candidate URLs in `_collector`, and the
integration uses that (source IP + port, which also works across containers and host port
mappings). The "Collector URL" setting in the integration is only for when none of the
reported addresses are reachable from HA (reverse proxy, different subnet). Without it the
takeover still works — you just lose the last three steps.

If the collector guesses its own address wrong, tell it explicitly:
`PUBLIC_URL=http://192.168.1.10:19991` in the `environment` block of `docker-compose.yml`.

When a sentence is *not* taken over, the reason is classified rather than hand-waved:

| Reason | When |
| --- | --- |
| Chat / playback | Nothing to control; playing, pausing, skipping and volume belong to Xiaoai |
| Mi Home device | A Mi Home device matched; Xiaoai executes it itself and we stay out of the way |
| Not included | The device exists in HA but is not in the takeover list — it is named, with a hint where to enable it |
| No device / no action | There is an action but no such device; or a device but no recognisable action |
| Asking / unclear / duplicate | Two devices match and it asked; the answer was unclear; another speaker already handled this sentence |

"Mi Home" is decided per **device**: if any entity on a device comes from the Mi Home
integration, the whole device counts as Mi Home (Mi Home switches are often wrapped as lights by
`switch_as_x`, so looking at a single entity's platform misses them).

## Quick start

```bash
git clone https://github.com/fanmr/echorosetta.git
cd echorosetta
docker compose up -d --build
```

Open `http://<host-ip>:19991`.

Or pull the prebuilt multi-arch image from GHCR (amd64 + arm64):

```bash
docker run -d --name echorosetta -p 19991:8080 \
  -v $(pwd)/data:/data -e TZ=Asia/Shanghai \
  --restart unless-stopped ghcr.io/fanmr/echorosetta:0.6.0
```

> The code is baked into the image; only `data/` is a volume. After pulling new source you must
> rebuild, otherwise the UI and API still run the copy inside the old image.

Without Docker: no `pip install` needed —
`DATA_DIR=./data PORT=8080 python -m app.main`.

## First run

1. Open the web UI → the **Login** page shows a QR code → scan it with the **Mi Home app**
2. **Speakers** → Refresh → tick the ones to collect (several are fine; effective immediately)
3. **Settings** → configure outputs (both can run at once)
4. **Status** → confirm it is polling; the last record appears live

> The polling interval is **per speaker**. Each one keeps its own schedule (1 second by
> default); two speakers do not slow each other down, and there is nothing to tune by hand.

## Output

### Local JSONL

Written to `data/records/heard-YYYY-MM-DD.jsonl`, one record per line:

```json
{"t":"2026-11-28T09:41:23","query":"打开台灯","answer":"没问题","rid":"ac9b3407...","device":{"name":"客厅音箱","miot_did":"1177303034","mina_id":"fa0e2148-...","hardware":"L17A"}}
```

| Field | Meaning |
| -------- | ---------------------------------------------- |
| `query` | Raw speech recognition result |
| `answer` | What Xiaoai replied. **A nice answer does not prove it executed** — it has been measured saying "okay" while nothing moved |
| `rid` | Xiaomi request id, used for de-duplication |
| `device` | Which speaker heard it: `name`, `miot_did`, `mina_id` (Mina deviceID), `hardware` (short model name). Records from 0.3.x lack this field |

The same sentence is often stored twice (different `rid`, 1–2 s apart); the collector
de-duplicates by `rid`. Two speakers hearing the same sentence is **two independent records**
(different `rid`, different `device`) — as it should be.

### Logs and execution receipts

Two more things live in `data/` so the UI is not blank after a restart or upgrade:

| Path | Content | Retention |
| ------------------------------- | ------------------------------- | -------- |
| `data/logs/app-YYYY-MM-DD.jsonl` | Raw log lines (time, level, message) | 7 days |
| `data/traces.json` | Last 48 execution receipts (was the speaker muted, which device moved, did it work) | 48 entries |

They are read back into memory at startup: the log page continues, "Recently heard" refills the
last 12 entries, and the five-step chains do not turn back into "no receipt yet" overnight.

Only records from the **last 24 hours** are restored: Xiaomi occasionally replays days-old
records after an offline period, and those must not show up as new sentences or be written to
the archive again.

Logs are newest-first by default (switchable), `warn` in yellow and `error` in red. With the HA
integration installed, takeover lines appear too:

```
08:51:42  HA · 接管「打开客厅灯」：客厅灯 打开（switch.turn_on），已说「好的，已打开客厅灯」
08:51:44  HA · 客厅灯 打开 → 有反应
08:52:03  HA · 接管「启动洗衣机」：等你确认，问了「确定要启动洗衣机吗？」
08:53:10  HA · 没有接管「打开电视」：这台设备在 HA 里找不到了
```

The spoken replies and log messages are currently Chinese; chat and Mi Home receipts are not
written to the log at all (they would emit two lines per sentence and bury the useful ones).
Duplicated receipts are logged once.

### Webhook

Each conversation is POSTed as JSON (same shape) — ready for Home Assistant / Node-RED / n8n:

```
POST http://<your-service>/api/webhook/<id>
Content-Type: application/json

{"t":"...","query":"打开台灯","answer":"没问题","rid":"...","device":{"name":"客厅音箱","miot_did":"...","mina_id":"...","hardware":"L17A"},
 "_collector":{"port":8080,"urls":["http://192.168.1.10:19991","http://172.19.0.2:8080"]}}
```

`_collector` is **for the HA integration**: it says where to send execution receipts, so the
address need not be typed in by hand. It is only added to the request body — records on disk and
other consumers never see it.

#### Failed pushes are retried

A dead downstream should not swallow a command. Most failures are "HA is restarting" (40–60 s)
or "the network hiccuped" (seconds); "turn on the light" that is dropped was simply never
executed. So failures enter a queue:

| Item | Value |
|---|---|
| Retry delays | 1 / 2 / 5 / 10 / 20 / 30 s |
| Attempts | 6 |
| Max age | 3 minutes (older records are not retried) |
| Queue size | 50, oldest dropped first |
| Order | Strictly FIFO — nothing jumps ahead of a failed head |

**Why not retry stale records**: "turn on the light" executed three minutes later is scarier
than not executed at all.

**Why order matters**: "turn on" failed, "turn off" succeeded, and a retry in the wrong order
becomes "off then on". So the queue waits instead of skipping.

Retries carry `_retry` (attempt number). The HA integration widens its rid de-duplication window
from 60 s to 10 minutes when it sees that — some failures are "HA received it but the response
timed out", and a retry minutes later would otherwise execute the same command twice.

The queue is persisted in `data/queue.json`, so it survives a restart or upgrade. The status
page shows `N 条待补推（最久 X 秒）` while entries are pending.

> One gap remains: if the first push really executed and HA restarts right after, `seen_rids`
> (in memory) is cleared, and the retry executes it again. Persisting dedup state would fix it;
> not done yet.

Receiving side in Home Assistant:

```yaml
triggers:
  - trigger: webhook
    webhook_id: <your webhook_id>
    allowed_methods: [POST]
    local_only: true
actions:
  - action: input_text.set_value
    target: { entity_id: input_text.last_said }
    data: { value: "{{ trigger.json.query }}" }
```

## Home Assistant integration (optional)

`custom_components/echorosetta/` is a custom Home Assistant integration: it receives the text
pushed by the collector and decides whether to take over, using **the device list you configure
in the UI** — nothing is hard-coded.

> The directory, domain, event names and service names are all `echorosetta`.

**Why it exists**: Mi Home devices are already handled by Xiaoai, and HA acting again would run
everything twice; non-Mi-Home devices cannot be handled by Xiaoai at all. The integration does
the sorting: leave to Xiaoai what it can do, and for what it cannot, interrupt it, say a short
acknowledgement, and let HA execute for real.

### Install (either way)

**Option 1 — copy the directory** (fastest):

```bash
cp -r custom_components/echorosetta <HA-config>/custom_components/
# restart HA
```

**Option 2 — app marketplace (Marketplace / HACS)**

1. Open **Marketplace** (HACS is part of the system since HA 2026.11; older versions still call
   it HACS)
2. Top-right ⋮ → **Custom repositories**
3. URL `https://github.com/fanmr/echorosetta`, category **Integration**, add
4. Search "EchoRosetta" → Download → restart HA

> Choose the official **GitHub** source. If you pick a mirror (e.g. `hasscn`) without being
> logged into GitHub in the marketplace, the lookup gets rate-limited by the shared egress and
> reports "repository not found", which is easy to misread.

Then **Settings → Devices & Services → Add integration → EchoRosetta**. Both routes converge
from here.

### Upgrade

Marketplace installs: press **Update**, then restart HA. The integration version matches the
collector version (`manifest.json`'s `version` equals the release tag), so one release updates
both.

Manual installs: copy the directory over again, then restart. Upgrading does not touch the
config entry — webhook URL, device list and confirmation list all stay. Only removing and
re-adding the integration creates a new webhook URL.

> **Coming from 0.2.x** requires one extra step: 0.3.0 renamed the domain from
> `xiaoai_control` to `echorosetta`, so HA treats it as a different integration. Add it again
> (the webhook changes, remember to update the collector). To keep the old lists, stop HA and
> edit the entry in `.storage/core.config_entries`: change `domain` to `echorosetta` and `title`
> to `EchoRosetta` — the webhook id is preserved.

### Configuration: one menu, three entries

Pressing **Configure** opens a **menu** (not a form) with a summary line on top:

```
已接管 39 台设备（其中米家 2 台） · 音箱 1 台
[ Devices & speakers ]  [ Pick Xiaomi devices ]  [ Finish ]
```

1. **Devices & speakers** — which devices may be taken over (light / switch / climate / vacuum
   / cover / water_heater / lock…). The list is a **whitelist**: non-Mi-Home devices plus the
   ones you already configured. The Mi Home check is per device, because a Mi Home switch's
   buttons are often wrapped as lights by `switch_as_x`.
   Devices from third-party clouds (`gree`, `midea_auto_cloud`, `roborock`…) are **not** Mi
   Home; whether Xiaoai can control them depends on whether they are bound into the Mi Home
   app. If not, take them over here.
2. **Pick Xiaomi devices** — lists only Mi Home devices (hundreds in the generic list are
   unpickable). Picking one means **HA will execute it**, so only pick what Xiaoai genuinely
   fails at. Indicator lights are excluded (pointless to take over). The button is hidden when
   there are no Mi Home devices at all.
3. **Finish** — just closes the dialog. Every screen saved on **Submit** already.

> Why a menu: an HA form has a single Submit button and no room for extra actions. Earlier
> versions used a "also take over Mi Home devices" checkbox, but it did not read as an action,
> and swapping the schema inside one screen did not reliably refresh the list.

On the **Devices & speakers** screen you also choose the speakers:

| Field | What it does |
| --- | --- |
| **Xiaomi speakers** | The speakers the collector is polling; one speaker ↔ one `media_player`. When Xiaoai cannot answer, the integration silences that speaker and replies in its place |
| **Aliases** | One per line: `switch.xxx = washing machine, tower`. Mis-heard names are the norm; wording here wins |
| **How to silence** | `duck` (default) or `gentle` — see below |
| **Per-speaker override** | One per line: `北卧音箱 = gentle`. Which speaker needs which mode has to be tested |
| **Collector URL** | e.g. `http://192.168.1.10:19991`. Lets HA send receipts back so the status page can draw the whole chain. Leave empty to auto-detect from the webhook source |

Silencing and speaking both happen on the same speaker, so selecting the speaker is enough —
there is **no separate notify entity to configure**. The integration finds
`notify.xxx_play_text` on the same `device_id`. It deliberately ignores the other notify
entities on that device ("execute text command"), because handing "好的，开了" to those makes
Xiaoai execute it as a command instead of saying it.

#### Making that half-sentence inaudible

Pulling cloud records is inherently 1–2 s slower than Xiaoai: by the time we read "turn on the
bedroom strip", it is already halfway through the sentence. That delay is outside our control
(cloud write + the other speaker's polling), so **no amount of muting hides the syllables that
already came out** — measured: 1.0 s and 1.5 s of muting leak the same number of characters.

What we can do is stop the rest:

| Mode | How | Best for |
| --- | --- | --- |
| **Duck** (default) | Volume to 0, then pause; restore the volume before speaking | Almost every model, including L05C where pause does nothing |
| **Gentle** | Pause only | L17A-class speakers where pause really works; one command less |

Volume 0 only makes it *inaudible*; playback keeps advancing. **The duration is computed, not
guessed**: from the full reply's character count (0.22 s/char + 0.3 s), clamped to 0.6–2.5 s.
A short "好的" needs 0.6 s; a long "没有发现可以操作的洗衣机，先去米家绑定设备吧" gets the full
2.5 s.

**Elapsed time is not subtracted**: the record timestamp is 1–7 s before we act, but the
*speech* does not follow that delay (a 19:13:37 record acted on at 19:13:44 still leaked only
the first two characters). Subtracting it would fall back to 0.6 s on late arrivals — i.e. no
muting at all. Only past 12 s do we assume it has finished and skip the mask.

The 2.5 s cap exists so the mask does not push our own reply too far back. Speakers play
**queued** — our acknowledgement would come after Xiaoai anyway — so muting mostly silences its
nonsense for free.

The original volume is persisted: if the process crashes or HA restarts with the volume still
at 0, it is restored on the next start (only when it is still 0, never overriding a volume you
set yourself). Pure silencing (no reply) holds 2.5 s.

Which mode a speaker needs has to be tested: say "turn on X" and check the third step on the
status page — `闪避：先压音量再停` (duck worked) or
`闪避：这台没有音量控制，退回只暂停` (no `volume_level` attribute, fell back to gentle).

#### Acknowledge first, report the result after

```
heard → decide to take over → silence Xiaoai (for the length of its sentence)
      → restore volume, say "好的"
      → call the service → re-check every 0.4 s
         · success   → (1.5 s later) "开了"
         · failure   → "北卧灯带没动"
         · unverifiable → treated as sent, "开了"
```

The acknowledgement does two jobs: it tells you "heard you" without waiting for verification,
and it pushes our own audio into the speaker to displace Xiaoai's sentence. When it actually
plays depends on how long Xiaoai still has to talk (we cannot speak while muting it): half a
second for a short reply, longer after a long one.

The result and the acknowledgement are at least 1.5 s apart — 0.8 s was heard as one sentence,
"好的，关了". Queued playback has no natural gap; we have to leave one.

Verification uses **the expected state**, not "did anything change": if the AC is already on,
"turn on the AC" changes nothing and a naive check would blame the device. `turn_on` expects
`on`, `turn_off` expects `off`, temperature expects `temperature`, brightness expects
`brightness`.

Unverifiable domains are not failures: button / scene / script have no lasting state, and
`media_player` on an L05C is always `on`. Those count as "sent", and the fifth step says so.

#### Multi-speaker pairing

The record carries `device.name` (e.g. "北卧音箱"); the integration compares it against each
`media_player`'s entity and device names and only speaks on that one.

Two levels, **you do not have to tick every speaker**:

1. Ticked in settings and the name matches → use it;
2. Not ticked (or mismatched) → look for a device with that name in HA; if exactly one has a
   `media_player`, use it.

- **No match, no voice** — even when only one speaker is configured. Falling back to "there is
  only one anyway" caused the living-room speaker to answer for the bedroom (fixed in 0.4.0).
- **Speaker missing from HA**: the action still runs, but nothing is interrupted and no reply is
  spoken — Xiaoai keeps saying "no such device". A warning is logged once.

#### Mis-heard names still work

Xiaoai's ASR is rarely exact: "复式" becomes "富士", "洗干" becomes "树干". Matching runs from
strict to fuzzy, four tiers, and takes the clear winner:

| Tier | Example |
| --- | --- |
| Exact | "打开北卧空调" |
| Full name inside the sentence | "打开**复式洗衣机**" |
| Only part of the name said | "打开**洗衣机**" → 复式洗衣机 |
| Homophone / typo (pinyin) | "打开**富士**洗衣机" → 复式洗衣机 (复式 = fùshì) |

When it genuinely cannot tell (e.g. "打开树干洗衣机" — both fit), it asks instead of guessing:
"要复式滚筒洗衣机，还是洗干一体机？说名字就行。" That question counts as a takeover, so the
other speaker only silences itself instead of asking again. Answer with the name ("洗干",
"速干", "复式", "一体机"), or "第一个" / "后者"; the original action is reused. If the answer
still matches both, it asks once more, then does nothing.

#### Confirmation: what counts as "yes"

Washing machines and the like can require confirmation. **Only "start" (启动) and "turn off"
(关闭) are intercepted**; "turn on" (打开) is not — it only powers the device.

- "启动洗衣机" → asks **"确定要启动洗衣机吗？要启动，就再说一遍刚才那句"** and does nothing yet;
- "关闭洗衣机" → asks only when the machine **is running** (running / paused / delayed / fault);
  when it is already idle (standby, off, finished) it **turns off directly without asking** —
  there is nothing to interrupt;
- "打开洗衣机" → no question, opens the requested switch only.

"Running or not" is read from the same device's **running-status** sensor (Midea
`running_status`: standby / running / paused / end / fault / delay) and the start-stop switch.
Only an explicit idle/off/finished state skips the question; unavailable means "cannot tell",
so it still asks — interrupting a wash costs more than one extra question. Such a turn-off is
logged as "没在洗、没再问".

**"Start" presses the start-stop switch; "turn on" only opens the power.** Name matching lands
on the power entity (the device's main entity), so "start" is redirected to the start-stop
switch and the power is opened first. "Turn on" never presses anything else — saying "turn on
the washing machine" and having it start washing is exactly the bug this avoids.

Repeating the original sentence is required; the same device and action phrased differently
("启动富士洗衣机" → "启动复式洗衣机") also counts.

Why not let people answer "好的"? **Xiaoai's conversation log only stores utterances with
intent** — a bare "好的" almost never appears (dozens of real records, not one). The
integration never receives it. And on speakers with continuous conversation, Xiaoai answers the
previous sentence instead ("先去米家绑定设备吧"). The original sentence always lands in the log
and is always recognisable.

L05C does not support continuous conversation, so you must say "小爱同学" again first. That is
fine: the wake-word record ("小爱同学" → "嗯，你说") **does not void the pending confirmation**
(it used to; fixed in 0.4.0). Sixty seconds without an answer, or a different device/action in
between, cancels it.

### Webhook URL back into the collector

The read-only webhook URL sits at the top of the Configure form — click it, press `Ctrl+A`,
copy. It is generated by HA and stored in the config entry, so **removing and re-adding the
integration changes it**.

### Supported commands

Devices are not hard-coded; the service is derived from the **domain**:

| domain | on | off | other |
| -------------------- | ---------- | -------------- | ------------------ |
| light / switch / fan | turn_on | turn_off | light: brightness / colour temp / colour |
| climate | turn_on | turn_off | set temperature / ±2° / mode |
| vacuum | start | return_to_base | pause |
| cover | open_cover | close_cover | stop_cover |
| media_player | media_play | media_pause | — |
| water_heater | turn_on | turn_off | set_temperature |
| lock | unlock | lock | — |

Devices are recognised by **longest friendly_name match** (area + name is also tried). Give
entities sensible names and it just works.

<details>
<summary>Lights: brightness, colour temperature, colour</summary>

| Phrase | Effect |
| --------------------------- | ------------------------- |
| "调到 30%" / "brightness 30" / "half" | `brightness_pct` |
| "brighter" / "dimmer" | `brightness_step_pct` ±20 |
| "brightest" / "dimmest" | 100% / 5% |
| "warm" / "yellow" | 2700K |
| "white" / "cool" | 6500K |
| "red" / "blue" / "green"… | `color_name` |

**Capabilities are checked against `supported_color_modes` before sending**: an `onoff`-only
light never receives brightness, a `color_temp`-only light never receives colour. Modern HA
expresses capabilities that way; the brightness/colour bits in `supported_features` are
deprecated.

</details>

<details>
<summary>Debugging: events and manual input</summary>

| Event | When |
| ---------------------- | ------------------------------------------------------------ |
| `echorosetta_heard` | Any text received (with `device`) |
| `echorosetta_skipped` | Not taken over (`reason`: chat / media / not_included / mi_device / no_device / no_verb / ambiguous / duplicate / unsupported / entity_missing …) |
| `echorosetta_action` | A service was actually called |
| `echorosetta_verified` | Verification result (`ok`: true / false / null, `why`: timeout or no_state, `ms`) |

Feed a sentence without a speaker:

```yaml
service: echorosetta.simulate
data: { query: "北卧空调调到24度" }
```

</details>

## Upgrading the collector

The **About** page shows the current version and can check for updates, install them in one
click and roll back if something breaks.

It also carries a **HA integration** card: the integration stamps its own version on every
execution receipt it sends back, and the collector compares it with its own. Older than the
collector → "可更新到 v0.6.0" (update available), telling you to press Update in the HA app
marketplace (HACS) and restart HA; equal → "已是最新" (up to date). The card stays hidden when no
integration is installed (or it never took anything over). Integrations older than 0.6.1 do not
send a version at all, so the card says "未知（0.6.0 及更早）" and asks you to update. Previously a
version mismatch was simply invisible.

It **only reads GitHub Releases** — there is no update-source field. It reads this
repository's `releases/latest`, takes `tag_name` as the version and the first `.tar.gz` asset as
the package, and verifies it against a `.sha256` asset when present.

> Forks can set `ECHOROSETTA_REPO=owner/repo` instead of editing code.

Flow: download → verify sha256 → back up the current code to `data/update/backup/<time>/` →
overwrite `app/` → exit, and `restart: unless-stopped` brings it back. A failed download or
checksum **never touches the existing code**.

Three things to know:

- The upgrade only changes code **inside the container**; `docker compose up -d --build` reverts
  it. For the long run, pull a new image instead.
- Only upgrades started from the **LAN / localhost** are executed — the UI has no auth by
  default (you can set an admin password), and an upgrade replaces the whole codebase.
- `data/` is untouched: config, tokens and records live outside `app/`.

## Admin password

No password by default — simplest for a trusted LAN. To keep visitors out: **Settings → Admin
password → type twice → save**. The browser then remembers for 30 days.

- Not stored in plaintext: PBKDF2-HMAC-SHA256 (200k rounds + 16-byte salt) in
  `data/config.json`
- Sessions are signed cookies, no server-side table — **changing the password invalidates old
  browsers immediately**, while upgrades and restarts keep you logged in
- Five wrong attempts lock for 60 seconds
- Unaffected: `/api/trace` (receipts from HA) and `/healthz`
- Forgotten password: delete the `"auth"` block from `data/config.json` and restart
- This only stops casual access: HTTP is plaintext; use an HTTPS reverse proxy if exposed

## Data and privacy

The API returns **everything the speaker heard**, including family chatter. Therefore:

- All data stays on your machine, in `data/`
- The login state is in `data/config.json` (mode 600) — it contains a passToken, which is
  account access. Do not share it
- The web UI is open to anyone on the LAN by default (see the admin password above)
- With JSONL off and no webhook configured, records only pass through memory
- The project talks to Xiaomi servers and nobody else

## FAQ

**Why not poll faster?** 1 second is the default and going below is not recommended. Higher
rates risk rate limits, and the endpoint has noticeable latency anyway. A "slow down after 10
quiet minutes" feature was tried (6 s, then 2 s) and removed: slowing down punishes exactly the
first sentence after a long silence — the one that needs speed most. Measured, 6 s let Xiaoai
finish the whole sentence, 2 s still leaked four characters, 1 s leaked one.

**Can it be exposed to the internet?** The UI has **no auth** by default. Keep it on a trusted
LAN, or put a reverse proxy with Basic Auth in front.

**Several speakers at once?** Yes. Tick as many as you like; each gets its own state, and every
record says which speaker heard it. Each keeps its own 1 s schedule; no manual staggering.

**Two speakers hear the same sentence — does it run twice?** No. The collector records both (it
should), and the HA integration de-duplicates **by text**: the same sentence is taken over once
within 8 seconds. Punctuation and filler words are stripped first, and `rid` cannot help here
because each speaker generates its own. Text is the main line of defence.

**But both get interrupted.** De-duplication only saves the action and the reply; it does not
spare the second speaker, which is saying "no such device" at that moment. So the second one is
still paused — it just does not execute or speak.

"Duplicate" means "this sentence was **taken over** within 8 s", not "this sentence appeared":
chat, unknown devices and Mi Home devices do not occupy the slot.

**Any relation to Xiaomi?** None. A personal reverse-engineering project, no official support.

## Known limitations

- **One account, one instance**: multiple instances multiply rate-limit risk (measured symptom:
  downstream executes everything twice)
- **More speakers = more requests**: N speakers means N requests per round; the spacing shrinks
  automatically, but a round still costs N × latency. Beyond ten, raise the interval
- **The API can change**: a Xiaomi update may break it
- **Only conversations Xiaoai processed**: records, not raw audio
- **The sentence Xiaoai already said cannot be un-said**: by the time the record arrives, it has
  finished "no such device". Ducking hides the tail, not the beginning — measured down to one
  or two syllables, but never silence. A "always muted" mode (keep the volume at 0 and restore
  only while speaking) is planned
- **Upgrades are not persistent**: rebuilding the image reverts them

## Development

```bash
DATA_DIR=./data_local PORT=8099 python -m app.main
```

```
app/
  main.py       HTTP server + API (stdlib http.server)
  xiaomi.py     QR login / token renewal / device and conversation endpoints
  poller.py     polling, de-duplication, output
  config.py     config persistence (data/config.json)
  updater.py    check / download / install / rollback
  static/       single-page front end (vanilla JS)
custom_components/echorosetta/
                Home Assistant integration
hacs.json       marketplace manifest
scripts/
  make_release.py  build release tarball + .sha256
docs/           logo and screenshots
```

**Read the comment at the top of `app/xiaomi.py` before touching the API**: `hardware` must be
the short model name (`L17A`), not `xiaomi.wifispeaker.l17a`; `deviceId` must be the Mina
deviceID, not the miotDID; and the client id in the User-Agent must match the deviceId bound at
login. Get any of these wrong and the error tells you nothing (`code=999`, or `code=0` with
`records:[]` which looks like "nobody spoke").

## Credits

- [TrackFerry](https://github.com/madrays/trackferry) — another open-source Xiaoai collector;
  some ideas came from it
- [Home Assistant](https://www.home-assistant.io/) — the target platform for the integration

## License

[MIT](LICENSE)
