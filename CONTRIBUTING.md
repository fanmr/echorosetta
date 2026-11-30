# 参与贡献

先谢谢你的时间。这个项目不大，但有几条约定能让改动更快被合并。

## 开发环境

不需要装任何依赖 —— 采集器只用 Python 标准库：

```bash
git clone https://github.com/fanmr/echorosetta.git
cd echorosetta
DATA_DIR=./data_local PORT=8099 python -m app.main
```

Windows 的 PowerShell 不认上面那种前置变量的写法，用这个：

```powershell
$env:DATA_DIR="./data_local"; $env:PORT="8099"; python -m app.main
```

浏览器打开 `http://127.0.0.1:8099`。Python 3.12+。

改前端不需要构建步骤：`app/static/` 下就是原生 HTML/CSS/JS，改完刷新即可（静态文件没加版本号，改完记得 `Ctrl+F5`）。

## 提交前

- Python 语法：`python -m compileall -q app custom_components scripts`
- 前端语法：`node --check app/static/app.js`（装了 Node 才用得上；没有就靠 CI）
- JSON 校验：`manifest.json`、`strings.json`、`translations/*.json` 必须是合法 JSON
- 改了 HA 集成：`strings.json` 和 `translations/zh-Hans.json` 要同步改，否则界面会出现 key 而不是文字

CI 会自动跑这些检查，本地先过一遍能省一轮往返。

## 提 PR

- 一个 PR 只做一件事，描述里写清楚**为什么**改
- 改了行为就在 `CHANGELOG.md` 里新增一节 `## [未发布]`（还没有这一节时自己加，发布时改成版本号）
- 涉及界面的改动，贴一张改前/改后截图最省事
- 不要提交 `data/`、`dist/`、任何含 token 的文件

## 几条容易踩的坑

改小米接口相关代码前，先看 `app/xiaomi.py` 顶部注释：

- `hardware` 参数要传型号短名（`L17A`），不是 `xiaomi.wifispeaker.l17a` —— 传错直接 `code=999`
- `deviceId` 要用 Mina deviceID，不是 miotDID —— 传错是 `code=0` 但 `records:[]`，看起来像「没有对话」
- User-Agent 里的 client id 必须与登录时绑定的 deviceId 一致

改采集与解析逻辑前，注意记录本身的几个特点：

- 唤醒词会**单独成一条**记录，跟后面那句分开
- 同一句话常被记成**两条**（`rid` 不同，相隔 1~2 秒），下游得自己去重
- 全新部署时首轮会拉回十几条历史；代码里按「进程启动时间 −10 秒」过滤掉了，
  改这块时别把这层过滤去掉，否则等于重放旧口令

改 HA 集成前：

- 灯光能力判断用 `supported_color_modes`，`supported_features` 里的亮度/颜色位已废弃
- 小爱 ASR 会把数字识别成中文（「21 度」→「二十一度」），解析必须同时认中文数字

## 改完怎么验证

采集器没有测试框架，靠跑起来看：

```bash
DATA_DIR=./data_local PORT=8099 python -m app.main
```

- **前端**：改 `app/static/` 后刷新页面即可，没有构建步骤
- **输出**：看 `data_local/` 下的 JSONL，或把 Webhook 指向一个临时接收端

HA 集成同样没有测试框架，**只能实装进 HA 试**，所以 PR 里请写清楚你在哪个版本上验证过：

1. 把改动的目录拷到 `<HA配置目录>/custom_components/`，重启 HA
2. 开发者工具 → 服务 → `echorosetta.simulate`，直接喂一句话，不用对着音箱喊
3. 开发者工具 → 事件，监听 `echorosetta_heard` / `echorosetta_skipped` / `echorosetta_action` /
   `echorosetta_verified`，能看到走到哪一步、为什么没接管

验证时**先用 `simulate` 排除音箱和 ASR 的干扰**，确认逻辑对了再去实机喊。

## 关于接口本身

项目依赖小米非公开接口。如果你的改动是「适配小米改版」，请在 PR 描述里附上请求与响应的样本
（**记得把 token、deviceId、账号信息打码**）。

## 发版（维护者）

一次发版要同时更新两样东西：采集器的发布包，和 HA 集成的版本号。**两者必须同号**
—— HACS 拿 release tag 当版本，HA 显示 `manifest.json` 里的 `version`，对不上用户就会看到错版本。

1. 改版本号：`app/__init__.py` 的 `__version__`、`custom_components/echorosetta/manifest.json`
   的 `version`、README 顶部 `version` 徽章、`CHANGELOG.md`（把 `## [未发布]` 改成 `## [x.y.z] - 日期`）
2. 自检：`python scripts/check.py` —— 版本不一致会直接报错，不用自己逐个核对
3. 打包：`python scripts/make_release.py` → `dist/echorosetta-<版本>.tar.gz` 和同名 `.sha256`
4. 发布：`gh release create v<版本> dist/echorosetta-*.tar.gz dist/echorosetta-*.sha256`

不需要给 HACS 传 zip 资产 —— 它直接读仓库里的 `custom_components/echorosetta/`。
但**只推 tag 不算发版**，必须是 GitHub 上的 Release，否则 HACS 和采集器的检查更新都看不到。

## 不想写代码也可以

- 报告失效：附上日志和复现步骤，比「用不了」有用得多
- 补充文档：README 里任何说不清楚的地方都值得改
- 分享用法：把自己的自动化配置发出来，别人可能正需要
