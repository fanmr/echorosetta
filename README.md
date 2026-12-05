<p align="center">  
  <img src="docs/logo.svg" width="112" alt="EchoRosetta">  
</p>

<h1 align="center">EchoRosetta</h1>

<p align="center">  
  小爱音箱听到的每一句话，都能变成你的指令。  
</p>

<p align="center">  
  <img alt="version" src="https://img.shields.io/badge/version-0.4.0-blue">  
  <img alt="license" src="https://img.shields.io/badge/license-MIT-green">  
  <img alt="python" src="https://img.shields.io/badge/python-3.12-3776AB?logo=python&logoColor=white">  
  <img alt="deps" src="https://img.shields.io/badge/dependencies-0-brightgreen">  
  <img alt="platform" src="https://img.shields.io/badge/arch-amd64%20%7C%20arm64-lightgrey">  
</p>

<p align="center">  
  <a href="#快速开始">快速开始</a> ·  
  <a href="#输出">输出格式</a> ·  
  <a href="#配套-ha-集成可选">HA 集成</a> ·  
  <a href="#常见问题">常见问题</a>  
</p>

---

**Echo** 是音箱听到的回声，**Rosetta** 是那块让人类重新读懂失传文字的石头。  
这个项目做的是同一件事：小爱音箱不会告诉你它听到了什么，但它把对话留在了云端 ——  
EchoRosetta 把那些记录拉下来，翻译成 JSONL 或 Webhook，交到你手里；  
再进一步，它还能把这些话接回你家里：一句话原本只能指挥米家设备，  
经过这里就能指挥 Home Assistant 里的任何东西 —— 灯、开关、脚本、非米家的第三方设备。

> [!WARNING]  
> 用的是**小米非公开接口**（Mina / 小爱后端）。它没有文档、随时可能变，  
> 也可能因为请求过频触发风控。请自己评估风险，别拿它做重要依赖。

## 能做什么

|          |                                      |
| -------- | ------------------------------------ |
| **扫码登录** | 用米家 App 扫一下，不碰账号密码；token 过期会提示重新登录   |
| **选音箱**  | 列出账号下所有小爱设备，勾几台采几台（**支持多台同时采集**）      |
| **实时采集** | 默认 1.5 秒轮询，实测从说话到落库约 1 秒             |
| **两种输出** | 本地 JSONL 文件 / POST 到任意 Webhook，可同时开  |
| **网页管理** | 登录、音箱、轮询参数、输出配置、运行日志、版本升级            |
| **自动续期** | passToken 换 serviceToken，4 小时一次      |
| **可选接管** | 配套 HA 集成，让 Home Assistant 接管小爱控不到的设备 |

零第三方依赖：整个采集器只用 Python 标准库，镜像基于 `python:3.12-alpine`，  
构建时不联网装包，arm64（群晖 / 飞牛 / 树莓派）和 x86 都能跑。

## 快速开始

```bash
git clone https://github.com/fanmr/echorosetta.git
cd echorosetta
docker compose up -d --build
```

打开 `http://<主机IP>:19991`。

> 代码是打进镜像的（只有 `data/` 是挂载卷）。拉了新代码后要重新构建，
> 否则网页和接口跑的还是旧镜像里的那一份：`docker compose up -d --build`。

不用 compose 也行：

```bash
docker build -t echorosetta:0.4.0 .
docker run -d --name echorosetta -p 19991:8080 \
  -v $(pwd)/data:/data -e TZ=Asia/Shanghai \
  --restart unless-stopped echorosetta:0.4.0
```

> 容器内固定监听 8080，宿主机端口随便改（compose 默认映射到 19991）。  
> 不想用 Docker：`pip install` 都不用，`DATA_DIR=./data PORT=8080 python -m app.main` 即可。

## 首次使用

1. 打开网页 →「登录」页会自动出现二维码 → 用**米家 App** 扫码确认
2. 「音箱」页 →「刷新列表」→ 勾选要采集的音箱（可以多台，勾完立刻生效）
3. 「设置」页 → 配输出（两种可以同时开）
4. 「状态」页看是否在跑，最后一条记录会实时显示

> 多台不用手动调间隔：「轮询间隔」是**每台音箱多久被拉一次**，台与台之间的间隔
> 自动取 `间隔 ÷ 台数`（两台 0.75 秒、五台 0.3 秒，默认间隔 1.5 秒）。
> 接口慢或台数很多时一轮跑不完，周期会自动顺延，状态页能看到实际周期。

## 输出

### 本地 JSONL

写在 `data/records/heard-YYYY-MM-DD.jsonl`，一行一条：

```json
{"t":"2026-11-28T09:41:23","query":"打开台灯","answer":"没问题","rid":"ac9b3407...","device":{"name":"客厅音箱","miot_did":"1177303034","mina_id":"fa0e2148-...","hardware":"L17A"}}
```

| 字段       | 含义                                             |
| -------- | ---------------------------------------------- |
| `query`  | 语音识别原文                                         |
| `answer` | 小爱怎么回答的。**注意：回答好听不代表它真的执行了** —— 实测过它答「好的」但设备没动 |
| `rid`    | 小米侧请求 ID，用于去重                                  |
| `device` | 哪台音箱听到的：`name`（米家里的名字）、`miot_did`、`mina_id`（Mina deviceID）、`hardware`（型号短名）。0.3.x 的老记录没有这个字段 |

同一句话常被记两条（`rid` 不同、相隔 1~2 秒），采集器已按 `rid` 去重。
多台音箱各自听到的同一句是**两条独立记录**（`rid` 与 `device` 都不同）——
比如客厅和书房同时听到「关灯」，本来就应该各记一条。

### Webhook

每条对话 POST 一个 JSON（同上），适合对接 Home Assistant / Node-RED / n8n：

```
POST http://<你的服务>/api/webhook/<id>
Content-Type: application/json

{"t":"...","query":"打开台灯","answer":"没问题","rid":"...","device":{"name":"客厅音箱","miot_did":"...","mina_id":"...","hardware":"L17A"}}
```

Home Assistant 侧接收示例：

```yaml
triggers:
  - trigger: webhook
    webhook_id: <你的 webhook_id>
    allowed_methods: [POST]
    local_only: true
actions:
  - action: input_text.set_value
    target: { entity_id: input_text.last_said }
    data: { value: "{{ trigger.json.query }}" }
```

## 配套 HA 集成（可选）

`custom_components/echorosetta/` 是一个 Home Assistant 自定义集成：  
接收采集器推来的文本，按**界面里配好的设备清单**决定是否接管。

> 目录名、domain、事件名、服务名全部是 `echorosetta`，与项目同名。

**为什么需要它**：米家设备小爱自己能控，HA 再动一次就是执行两遍；非米家设备小爱控不了。  
集成负责这一步分拣 —— 该让小爱做的保持不动，小爱做不到的，打断它的话、补一句「好的」，再由 HA 真正执行。  
哪些设备属于哪一类**由你在界面里定**，不写死在代码里。

### 安装（两种方式任选）

**方式一：手动拷贝**（最快，不用等应用市场）

```bash
cp -r custom_components/echorosetta <HA配置目录>/custom_components/
# 然后重启 HA
```

**方式二：应用市场（Marketplace / HACS）**

1. 打开 **应用市场**（HA 2026.11 起 HACS 已并入系统，旧版仍是「HACS」）
2. 右上角 ⋮ → **自定义存储库**
3. 地址填 `https://github.com/fanmr/echorosetta`，类别选 **Integration**，添加
4. 搜「EchoRosetta」→ 下载 → 重启 HA

> 下载源选 **GitHub 官方**。若选了镜像（如 `hasscn`）又没在应用市场里登录 GitHub，
> 查询仓库这一步会被共享出口限流，报的是「仓库不存在」之类的错，很容易误判。

装完打开「设置 → 设备与服务 → 添加集成 → **EchoRosetta**」，两种方式后续步骤一样。

### 升级

应用市场装的：在应用市场里点 **更新**，然后重启 HA。
集成版本与采集器同号（`manifest.json` 的 `version` 等于 release tag），发一次版两边一起更。

手动装的覆盖目录即可：

```bash
cp -r custom_components/echorosetta <HA配置目录>/custom_components/
# 重启 HA
```

升级不动集成条目：webhook 地址、实体清单、确认名单都存在条目里，不用重新配。
0.3.x 里单选的那台音箱会自动沿用（表单里变成多选列表里的一项），想加更多台时再进配置勾上即可；
播报实体从 0.4.0 起不用再手填，按同一台设备自动配对。
只有**卸载重装**会换 webhook 地址，那时要回采集器「输出 · Webhook」重填。

> **从 0.2.x 升上来要额外一步**：0.3.0 把 domain 从 `xiaoai_control` 改成了 `echorosetta`，
> HA 会把它当成另一个集成，原来的条目不再生效。重新添加一次即可（webhook 会变，记得回采集器重填）。
> 想保留原有的实体清单和确认名单：停掉 HA，把 `.storage/core.config_entries` 里那个条目的
> `domain` 改成 `echorosetta`、`title` 改成 `EchoRosetta` —— webhook id 原样保留，采集器不用改配置。

### 配置：一个入口菜单，三项

点「配置」进入的是**菜单**（不是表单），上面一行写着当前配置概览：

```
已接管 39 台设备（其中米家 2 台） · 音箱 1 台
[ 设备与音箱 ]  [ 挑选要接管的米家设备 ]  [ 完成 ]
```

1. **设备与音箱**：选哪些设备允许被语音接管（多选，支持 light / switch / climate / vacuum / cover / water_heater / lock…）。
   列表是**白名单**：只列非米家设备 + 你已经配过的。判断是按**整台设备**来的 ——
   米家开关的每个按键常被 `switch_as_x` 包成 `light`，只看集成平台会漏掉，
   所以同一台设备上只要有一个米家实体，这台设备的所有实体都算米家。
   用第三方云接入的（`gree`、`midea_auto_cloud`、`roborock`…）不算米家，会正常出现在列表里 ——
   它们能不能被小爱指挥，取决于设备有没有绑进米家 App，没绑就得靠这里接管。
2. **挑选要接管的米家设备**：只列米家设备（上百台混在通用列表里没法挑）。
   挑完点提交会**回到菜单**，概览里的「其中米家 N 台」立刻变化，进「设备与音箱」也能看到它们、当场取消。
   **挑中就等于交给 HA 执行**，所以只挑小爱确实搞不定的：认不出的型号、被 `switch_as_x` 包过一层的插件。
   开关面板上的「指示灯」不列进去（接管没意义）。集成里没有任何米家设备时，这个按钮不出现。
3. **完成**：只是关掉对话框。前面每一屏点「提交」时就已经写进配置了，随时退出都不丢。

> 为什么是菜单：HA 的表单里只有「提交」一个按钮，放不进额外动作。
> 早期版本用「勾选『还要接管米家设备』再提交」绕这个限制，但勾选框看不出是个动作，
> 而且同一屏内换 schema 前端不一定重新拉列表（实测勾了列表纹丝不动）。菜单是最直白的做法。

「设备与音箱」这一屏里还要选音箱：

| 字段 | 起什么作用 |
| --- | --- |
| **小爱音箱**（可多选） | 选**采集器正在采的那几台**，一台音箱对应一个 `media_player`。小爱答不上来时会一直念「没有这个设备」，集成先把这台音箱的话停住，再替它说一句 |
| **别名**（可选） | 一行一个 `switch.xxx = 洗衣机, 小复`。小爱把名字听错是常态，这里写的叫法优先认 |

「停嘴」和「说话」是同一台音箱上的两件事，所以只选音箱就够，**不用另外配播报实体**：
集成按 `device_id` 自动找这台音箱的 `notify.xxx_play_text` 去念那句话。同设备上还有
「播放控制」「执行文本指令」这类 notify 实体，集成只认 `play_text` —— 把「好的，开了」
丢给「执行文本指令」，小爱会当成一句指令去执行，而不是念出来。

#### 多台音箱：只在「听到这句话的那台」出声

采集器记录里带 `device.name`（如「北卧音箱」），集成拿它和每个 `media_player` 的
实体名/设备名比，只在那台上停嘴、补句。

配对分两级，**不用在设置里把每台音箱都勾一遍**：

1. 设置里勾了、名字又对得上 → 用勾的那台；
2. 设置里没勾（或勾错了）→ 在 HA 里按名字找：采集器报「北卧音箱」，HA 里那台叫
   「北卧音箱」的设备下面挂着 `media_player`，就是它。唯一命中才用，找不到就只执行动作、
   不出声。日志里记一次「按名字自动配到 …」，设置页的音箱列表也会标出来。

- **对不上就不吭声** —— 这条对「只配了一台音箱」同样成立。以前会退化成「反正就这一台」，
  于是对北卧说话、客厅莫名「好的」（0.4.0 修掉）。
- **HA 里确实没有这台**（没接入、或被禁用）：动作照常执行，但不会打断它、也不会替它补一句
  —— 小爱仍会念它自己的「没有这个设备」。日志里会警告一次。
- 设置页顶部会列出**采集器最近上报过哪些音箱**，以及每台配到了哪个 `media_player`。

#### 名字听错也能控

小爱的 ASR 很少一字不差：实测把「复式」听成「富士」、「洗干」听成「树干」。匹配从硬到软
分四档，取「明显领先」的那一个：

| 档 | 例子 |
| --- | --- |
| 完全一样 | 「打开北卧空调」 |
| 名字整串出现在句子里 | 「打开**复式洗衣机**」 |
| 句子里只说了名字的一部分 | 「打开**洗衣机**」→ 复式洗衣机 |
| 同音 / 错字（按拼音比） | 「打开**富士**洗衣机」→ 复式洗衣机（复式 fùshì） |

真的分不出来时（比如「打开树干洗衣机」，两台都像）不瞎猜，反问一句
「要复式滚筒洗衣机，还是洗干一体机？」—— 这句也算接管过，另一台同一句只会停嘴，
不会再问一遍。怎么叫都不顺口，就在「别名」里写死。

之后在「设置 → 设备与服务 → EchoRosetta → 配置」随时改。

### 把 Webhook 地址填回采集器

集成装好后打开上面那个「配置」，表单最上面是一条**只读**的 Webhook 地址 ——  
点进输入框按 `Ctrl+A` 全选复制即可（改不了也不用改；HA 的配置表单不提供剪贴板按钮）。

地址由 HA 生成、存在集成条目里，所以**卸载重装会换一个新的**，记得回来重新复制。

### 支持的说法

不写死设备，只按 **domain** 派生服务：

| domain               | 开          | 关              | 其他                 |
| -------------------- | ---------- | -------------- | ------------------ |
| light / switch / fan | turn_on    | turn_off       | 灯：亮度 / 色温 / 颜色（见下） |
| climate              | turn_on    | turn_off       | 设温度 / ±2 度 / 切模式   |
| vacuum               | start      | return_to_base | pause              |
| cover                | open_cover | close_cover    | stop_cover         |
| media_player         | media_play | media_pause    | —                  |
| water_heater         | turn_on    | turn_off       | set_temperature    |
| lock                 | unlock     | lock           | —                  |

设备靠 **friendly_name 最长匹配**识别（会同时试「区域名 + 名称」），给实体起个像样的名字就能用，不用改代码。

<details>

<summary>灯：调光 / 调色温 / 调颜色都怎么说的</summary>

以「左床头灯」为例：

| 说法                          | 效果                        |
| --------------------------- | ------------------------- |
| 左床头灯调到 30% / 亮度调到 30 / 调到一半 | `brightness_pct`          |
| 左床头灯亮一点 / 暗一点               | `brightness_step_pct` ±20 |
| 左床头灯最亮 / 最暗                 | 100% / 5%                 |
| 左床头灯暖光 / 黄光                 | 2700K                     |
| 左床头灯白光 / 冷光                 | 6500K                     |
| 左床头灯换成红色 / 蓝色 / 绿色…         | `color_name`              |

**下发前会按 `supported_color_modes` 校验能力**：只有 `onoff` 的开关型灯不会收到亮度指令，  
只有 `color_temp` 的灯不会收到颜色指令 —— 避免把设备不支持的东西发过去报错。

> 现代 HA 用 `supported_color_modes` 表达能力，`supported_features` 里的亮度/颜色位已废弃，别再用位运算判断。

</details>

<details>

<summary>调试：事件与手动喂话</summary>

| 事件                     | 时机                                                           |
| ---------------------- | ------------------------------------------------------------ |
| `echorosetta_heard`    | 收到任意文本（带 `device`，多台时能看出是哪台听到的）                              |
| `echorosetta_skipped`  | 没接管（`reason`: no_verb / no_device / mi_device / unsupported） |
| `echorosetta_action`   | 真的调用了服务                                                      |
| `echorosetta_verified` | 执行后回查结果（`ok`: true/false）                                    |

绕过音箱直接喂一句话：

```yaml
service: echorosetta.simulate
data: { query: "北卧空调调到24度" }
```

</details>

## 升级

页面「关于」里显示当前版本，可以检查更新、一键升级、出问题再回滚。

**只从 GitHub Releases 拉取**，没有「更新源」可填：读本仓库的 `releases/latest`，
`tag_name` 当版本号、第一个 `.tar.gz` 资产当发布包；同一个 release 里如果还有
`.sha256` 资产，会下载来校验。没有 release 时就只提示「已是最新版本」。

> fork 出去的仓库用环境变量 `ECHOROSETTA_REPO=用户名/仓库` 指过去，不用改代码。

升级流程：下载 → 校验 sha256（有 `.sha256` 资产时）→ 备份现有代码到 `data/update/backup/<时间>/`  
→ 覆盖 `app/` → 进程退出，由 compose 的 `restart: unless-stopped` 拉起来。  
校验失败或下载失败**不会动现有代码**。

三条必须知道：

- 升级只改**容器内**的代码，`docker compose up -d --build` 重建镜像会覆盖回去。  
  长期还是应该发镜像、拉新镜像重启（这条链路留给愿意搭镜像仓库的人）。
- 只有**内网/本机**发起的升级才会执行 —— 整个页面没有鉴权，而升级会整体替换代码，别裸奔到公网。
- `data/` 不受影响：配置、登录态、采集记录都不在 `app/` 里。

## 数据与隐私

这个接口拿到的是**这台音箱听到的全部对话**，包括家人闲聊。所以：

- 所有数据只在你自己的机器上：`data/` 目录
- 登录态存在 `data/config.json`（权限 600），**里面有 passToken，等于账号访问权，别外传**
- 关掉「保存 JSONL」且不配 Webhook，就只在内存里过一遍，不落盘
- 项目本身不向任何第三方发送数据，只跟小米服务器通信

## 常见问题

**为什么不用更快的轮询？**  
默认 1.5 秒，不建议低于 1 秒。请求频率越高越容易触发风控，而且接口本身有明显延迟。

**能在公网访问吗？**  
网页默认**没有鉴权**，请只在可信内网暴露。要公网访问请自己加反向代理 + Basic Auth。

**能同时采集多台音箱吗？**  
能。设备页勾几台就采几台，每台各自有一份运行状态；一条记录会标明是哪台听到的。
采集是串行的，N 台就是每轮 N 次请求；台与台之间的间隔自动按 `间隔 ÷ 台数` 分摊，
所以多选几台不用手动改间隔 —— 一轮的总周期仍按你设的间隔走，接口慢才会顺延。

**多台音箱都听到同一句，会不会执行两遍？**  
不会。采集器会各记一条（本来就该各记一条），HA 集成那边按**文本**去重：
同一句话 8 秒内只接管一次。比较前会去掉标点和「吧/啊」这类语气词，
所以「打开台灯」和「打开台灯吧」算同一句；中间夹了别的对话也不影响。
两台音箱的 `rid` 是各自生成的，靠 `rid` 拦不住，文本这道才是主防线。

**但两台都会被打断。** 去重只省掉「执行动作」和「补一句」，**不会**放过没接管的那台：
小爱这时候正在念「没有这个设备」，不压住它，两台就会一起念。所以第二台到达时
仍然会 `media_pause` 自己那一台，只是不执行、不补句 —— 出声的只有第一台。

判断「重复」用的是「8 秒内这句**被接管过**」，不是「这句话出现过」：
闲聊、认不出设备、米家自己的设备都不占位，不会因为它们把别的音箱打断。
（这也顺带保证：第一台问出「确定要启动洗衣机吗」之后，第二台的同句不会把这次
待确认作废。）

**和小米官方有什么关系？**  
没有。纯个人逆向实现，不提供任何官方支持。

## 已知限制

- **单账号单实例**：同一账号起多个实例会放大风控风险，别这么干（实测症状是下游执行两遍）
- **多台＝请求量叠加**：串行拉取，N 台每轮 N 次请求；台间间隔会自动缩小，
  但一轮的最短耗时仍是 N × 接口延迟。台数特别多（十台以上）只能把间隔调大
- **接口可能变**：小米改版后可能失效，需要跟进
- **只覆盖「小爱处理过的对话」**：拿到的是对话记录，不是原始音频
- **管不住小爱自己先答的那句**：我们拿到的是对话记录，等记录到手，小爱已经把
  「没有这个设备」念完了。集成能做的是「同一句只执行一次」+「不让别的房间替你答」，
  停嘴只能压住还没念完的尾巴
- **升级不持久**：重建镜像会回退，见上文

## 开发

```bash
DATA_DIR=./data_local PORT=8099 python -m app.main
```

```
app/
  main.py       HTTP 服务 + API（标准库 http.server）
  xiaomi.py     扫码登录 / 令牌续期 / 设备与对话接口
  poller.py     轮询、去重、输出
  config.py     配置持久化（data/config.json）
  updater.py    检查更新 / 下载安装 / 回滚
  static/       单页前端（原生 JS，二维码由小米生成、服务端转交 PNG）
custom_components/echorosetta/
                Home Assistant 自定义集成（应用市场认的就是这个路径）
hacs.json       应用市场清单（名称、最低 HA 版本）
scripts/
  make_release.py  打发布包 + 生成 .sha256
docs/            logo 与宣传图
```

**改小米接口前先看 `app/xiaomi.py` 顶部注释**：`hardware` 要传型号短名（`L17A`）而不是  
`xiaomi.wifispeaker.l17a`；`deviceId` 要用 Mina deviceID 而不是 miotDID；UA 里的 client id  
必须与登录时绑定的 deviceId 一致。这三条错了，报错信息毫无线索（`code=999`，或者  
`code=0` 但 `records:[]` 看起来像「没有对话」）。

## 致谢

- [TrackFerry](https://github.com/madrays/trackferry) —— 同为小爱对话采集的开源实现，思路有参考
- [Home Assistant](https://www.home-assistant.io/) —— 集成部分的目标平台

## License

[MIT](LICENSE)
