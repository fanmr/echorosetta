# GitHub 仓库设置清单 · echorosetta

仓库：`github.com/fanmr/echorosetta`　当前：**Private**　首推时间：2026-11-29

现状（2026-11-30 19:22）：仓库已转 public，历史已压成**单个首提交**（`f7acad0 EchoRosetta 0.3.0`，51 个文件），`LICENSE` / `README` / `CHANGELOG` / `SECURITY` / `CONTRIBUTING` / CI 工作流 / Issue 模板 / `dependabot.yml` / logo 全部就位。下面按左侧 Settings 菜单的顺序，标出**哪些现在就该点、哪些要等转 public、哪些不用碰**。

---

## 一、「门面」三项 + General —— 现在就做

**先纠正一个容易找错的地方：Description / Website / Topics 不在 Settings 里。**

它们在**仓库首页**右侧的 About 区块 —— 点 About 旁边那个**齿轮图标**，弹窗里三个字段一起填，点 *Save changes*。私有仓库第一次进去，About 区域会显示 `No description, website, or topics provided`，直接点齿轮即可。看不到齿轮 = 没有写权限。

> 找不到 About 时按这个顺序排查：① 地址栏必须是 `github.com/fanmr/echorosetta`，**别带 `/settings`**；② 浏览器窗口拉到 1200px 以上——窗口窄时右侧栏会掉到文件列表下方，看起来像“根本没有 About”；③ 中文界面下标题可能显示为「关于」，但齿轮位置不变（标题右边）；④ 仓库非空才有，本仓 46 个文件、默认分支 `main`，一定在。

**Social preview 是例外：私有仓库根本不显示这一项。** 2026 年 11 月起，GitHub 只在 **public 仓库**的 Settings → General 页最下面（Danger Zone 上方）渲染 Social preview 区块。所以现在滚到底看不到是正常的，不是界面改版、也不是没加载完。旧文档里“可以上传到私有仓库、只是不能从私有仓库分享”的说法已经过时。

> 实测记录：2026-11-29，`fanmr/echorosetta`（Private）Settings → General 滚到底，**无 Social preview**；同一页面 Features / Danger Zone 均正常显示。

| 位置 | 项目 | 填什么 | 理由 |
|---|---|---|---|
| 仓库首页 → About → 齿轮 | Description | 把小爱音箱听到的对话搬到你自己的系统，可让 Home Assistant 接管小爱控不到的设备 | 仓库列表、搜索结果、个人主页里唯一的一句话说明，上限 350 字符 |
| 同上 | Website | 留空 | 没有官网，填了反而像死链 |
| 同上 | Topics | `xiaomi` `mi-ai` `home-assistant` `hacs` `speech-to-text` `iot` `self-hosted` | 最多 20 个，直接参与搜索匹配；`home-assistant` + `hacs` 也是 HACS 仓库的惯例标识，转 public 后靠它被搜到 |
| Settings → General（页底，**仅 public 仓库显示**） | Social preview | 转 public 后上传 `docs/social-preview.png`（1280×640，<1 MB） | 私有仓库没有这一项；**GitHub 不会自动读仓库里的图**，必须手动传一次，否则分享链接是灰底卡片 |
| Settings → General → Features | Issues | 保持勾选 | Issue 模板 `.github/ISSUE_TEMPLATE/` 已就位 |
| 同上 | Discussions | 暂时关 | 没人讨论时开着等于多个空入口；等有人提问再开 |
| 同上 | Wikis | 关 | 文档都在 `README` / `docs/`，两处维护必分叉 |
| 同上 | Projects / Sponsorships | 关 | 单人项目用不上 |
| 同上 | Preserve this repository | 不勾 | 北极代码库存档计划，公开项目才谈得上 |
| Settings → General | Default branch | `main`，不要改 | 本地已跟踪 `origin/main`，改名要同步本地 |
| Settings → General → Pull Requests | 合并方式 | 关掉 *Allow merge commits*，只留 Squash 和 Rebase | 保持线性历史，`git log` 好读 |

> **2026-11-30 已用 `gh` 填好**：Description（与上表一致）、7 个 Topics、`Projects` 关、`Wikis` 关、`Discussions` 未开、合并后自动删分支开、`Allow merge commits` 本来就是关的。Website 留空，Social preview 仍要等转 public。

---

## 二、Access —— 现在不用动

- **Collaborators**：目前只有你自己，保持空。
- 以后要加人：给 **Write** 就够，别给 Admin；`main` 的保护在下一节做。
- **Moderation**、**Interaction limits**：等有外部 PR 再说。

---

## 三、Branches / Rulesets —— 已生效（2026-11-30 19:22）

**实测**：Free 计划的私有仓库既没有 Rulesets，也没有经典分支保护，两个接口都返回

> Upgrade to GitHub Pro or make this repository public to enable this feature.

转 public 之后发现仓库里**已经存在**一个 `protect-main`（建自 11-29 19:59，私有期间不生效），内容正好是需要的两条，不用新建：

| 项 | 值 |
|---|---|
| Ruleset | `protect-main`（id `28334384`） |
| Enforcement | **Active** |
| Target branches | 默认分支 `main`（`~DEFAULT_BRANCH`） |
| 规则 | `deletion`（禁止删分支）、`non_fast_forward`（禁止强推） |
| 未勾 | Require a pull request、Require status checks（单人开发会把自己卡住） |

**顺序上那个坑已经绕过了**：强推是在转 public 之前完成的，所以没有被自己拦住。现在这条规则会拒绝一切强推，实测强推返回：

```
remote: - Cannot force-push to this branch
 ! [remote rejected] f7acad0 -> main (push declined due to repository rule violations)
```

确实需要改写历史时，先停用：

```bash
gh api -X DELETE repos/fanmr/echorosetta/rulesets/28334384   # 删掉
gh api repos/fanmr/echorosetta/rulesets/28334384             # 复查
```

---

## 四、Actions —— 已修好（原设置让 CI 一次都没跑起来）

路径：Settings → Actions → General

**2026-11-30 的实测发现**：仓库原本的 `allowed_actions` 是 `local_only`（只允许本仓库自己的 action）。而工作流第一步就是 `actions/checkout@v4`，启动时被策略拦下，于是**每次 push 的 run 都是 `startup_failure`、0 秒结束、一条日志都没有**。翻记录能看到前面所有 push 全红，看起来像 CI 没配好，实际是权限挡在启动之前。

现改为「Allow selected actions」，勾上 **GitHub-owned** + **Verified creators**。必须放行 Verified，因为多架构作业用的是 `docker/setup-qemu-action`、`docker/setup-buildx-action`、`docker/build-push-action`（Docker 组织，不是 GitHub 官方）。改完手动 `workflow_dispatch` 触发一次，`CI` 跑通。

| 项目 | 现在的值 | 说明 |
|---|---|---|
| Actions permissions | Selected：GitHub-owned ✅ / Verified creators ✅ | 官方 + 已验证作者够用，不必全开 |
| Workflow permissions | **Read repository contents**（默认） | CI 只读代码，被投毒的工作流也改不了仓库 |
| Fork pull request workflows | Require approval for first-time contributors（默认） | 转 public 后挡陌生人的 PR |
| Allow GitHub Actions to create and approve pull requests | 不勾 | 用不到 |
| Require SHA pinning | 不勾 | 想更严可以钉 action 的 commit SHA，改起来麻烦些 |

私有仓库的免费额度是每月 2000 分钟，这套 CI 每次约 1–2 分钟，够用。

CI 干三件事：
1. `代码校验`：`scripts/check.py`（语法 / JSON / 翻译键 / 集成目录与 domain / 版本一致性）+ `node --check app/static/app.js` + `.github/` 下所有 yml 的语法
2. `镜像构建与启动冒烟`：`docker build` → 起容器 → 探 `/healthz`、`/api/version`、核对容器报的版本与源码 `__version__` 一致、首页 200 → 清理
3. `多架构构建`：只在**打 tag 或手动触发**时跑，用 QEMU 试构建 `linux/amd64` + `linux/arm64`（不推送），平时 push 不受影响

---

## 五、Security and quality —— 分两步

路径：Settings → Security and quality（旧版叫 Code security and analysis）

| 能力 | 私有仓库（Free 计划） | 怎么办 |
|---|---|---|
| Dependabot alerts | **可用** | **已开启**（2026-11-30 实测返回 204），有已知漏洞直接告警 |
| Dependabot security updates | **可用** | **已开启**（`automated-security-fixes.enabled = true`），会自动提 PR 升到安全版本 |
| Dependabot version updates | 需配置 | 已加 `.github/dependabot.yml`：每月查 GitHub Actions 与基础镜像，有配置即生效 |
| Secret scanning / push protection | 不可用 | 免费计划只对**公开**仓库开放 |
| Code scanning（CodeQL） | 不可用 | 同上，私有仓库要 GitHub Code Security（付费） |
| Private vulnerability reporting | 不可用 | 只对公开仓库开放 |

由此带来一个**现在就会踩的坑**：`SECURITY.md` 里写的 `https://github.com/fanmr/echorosetta/security/advisories/new` 在私有仓库下打不开。所以那份文档里同时留了邮箱（`fanmr2008@hotmail.com`），转 public 之前走邮箱，转了之后两条路都通。

本项目基本没有第三方依赖（采集器只用 Python 标准库、集成 `requirements: []`），Dependabot 的价值主要在**基础镜像**和 **Actions 版本**上——这也是唯一值得盯的地方。

---

## 六、暂时完全不用动的

| 菜单 | 为什么 |
|---|---|
| Pages | 网页界面由采集器自己提供（`/static/`），不需要 GitHub Pages |
| Webhooks / Environments / Deploy keys | 目前没有外部 CI/CD 需要回调或部署密钥 |
| Codespaces | 想在线改代码再说 |
| Integrations | 没接 Slack / 第三方 |

---

## 七、转 public 之前要补的

顺序按性价比排：

1. **history 再扫一遍**（已完成）：51 个文件里没有 `data/`、`*.jsonl`、`.workbuddy/`、`任务交接.md`；提交者邮箱是 `fanmr@users.noreply.github.com`，不暴露真实邮箱。
2. **打 tag 与 Release**：先 `python scripts/make_release.py` 产出 `dist/echorosetta-0.3.0.tar.gz` 和同名 `.sha256`，
   再 `gh release create v0.3.0 dist/echorosetta-0.3.0.tar.gz dist/echorosetta-0.3.0.sha256 --title "EchoRosetta 0.3.0" --generate-notes`。
   这台机器没装 `gh`，要么装一次，要么在网页 Releases → Draft a new release 里手填 tag、粘贴摘要、上传两个文件。
   开源项目没有 Release 页会显得半成品。
   - HACS 只认**已发布的 release**，只推 tag 不算；tag 必须与 `custom_components/echorosetta/manifest.json` 里的 `version` 相同（`scripts/check.py` 会卡这条）。
   - HACS 不需要额外的 zip 资产，它会自己下对应 tag 的源码包；附件里的 `.tar.gz` 是给采集器自更新用的。
   - logo 不用当附件：写 release 说明时直接把 `docs/logo.png` 拖进输入框，GitHub 会托管成图片链接。
3. **转 public 后立刻开三个开关**：Secret scanning + Push protection、CodeQL（默认查询套件即可）、Private vulnerability reporting。
4. **arm64 多架构镜像**：CI 已加 QEMU + buildx，打 tag 或手动触发时会试构建 `linux/amd64` + `linux/arm64`（只验证能构建，不推送）。要让群晖 ARM 用户直接 `docker pull`，还得把镜像推到 ghcr 并在 README 里给拉取命令——这一步要不要做，等你定。
5. **LICENSE 版权人**：现在是 `fanmr`，想用真名再改（改了要同步 `README` 末尾）。
6. **仓库改名 / 转移**：不需要，`echorosetta` 已经是最终名字。

---

### HACS 自定义仓库的前置条件（代码侧已就位）

用户在 HACS 里「集成 → ⋮ → 自定义存储库」填 `https://github.com/fanmr/echorosetta`、类型选 Integration 就能装。HACS 会先做结构校验，缺一项就报 `Repository structure … is not compliant`：

| 要求 | 现状 |
|---|---|
| 仓库 **public** | 待转；私有仓库 HACS 根本装不了 |
| 根目录 `custom_components/<domain>/`，且只能有一个 | 已从 `ha_integration/` 搬到根目录 |
| 根目录 `hacs.json`，至少 `name` | 已加（另带 `homeassistant` 最低版本、`country`） |
| `manifest.json` 含 domain / name / version / documentation / issue_tracker / codeowners | 已补齐；`version` 与采集器同步 |
| `brand/icon.png` | 已有整套 `brand/`（logo、@2x） |
| README | 已有 |
| 已发布 **release** | 待打 `v0.3.0`；HACS 拿 tag 当版本，只推 tag 不算发版 |

## 八、几个容易忘的事实

- **这台机器访问 GitHub 要走 SSH 443**。`github.com` 的 HTTPS 被重置（`git ls-remote` 直接 Empty reply），`ssh.github.com:443` 是通的，`~/.ssh/config` 里已经配好 `Host github.com → HostName ssh.github.com / Port 443`。所以远端仍写最标准的 `git@github.com:fanmr/echorosetta.git`，不用改。
- **clone 别人的仓库**同理，走 SSH 或改 https 到镜像；`git clone https://github.com/...` 在这台机器上会失败。
- **Social preview 只认手动上传**，改仓库里的 png 不会自动同步。
- **转 public 不可逆到「曾经公开过」**：即使改回 private，已经被人 clone/fork 的内容收不回来。所以第 7 节第 1 步的 history 检查必须做在前面。
- **Free 计划的私有仓库没有 Rulesets，也没有经典分支保护**（实测 403：`Upgrade to GitHub Pro or make this repository public`）。所以「保护 main」只能等转 public 时再做。
- **Actions 默认策略是 `local_only`，会让最普通的 `actions/checkout` 直接 `startup_failure`**（0 秒、无日志）。这个仓库就踩过：11-29 到 11-30 的 5 次 push 全红，翻不到任何原因。碰到「run 起不来、耗时 0s」，先查 Settings → Actions → General 的允许范围。
- **`gh` 已装但不在 bash 的 PATH 里**：在 `C:\Program Files\GitHub CLI\gh.exe`。在 Git Bash 里要用完整路径调用，例如
  `GH="/c/Program Files/GitHub CLI/gh.exe"`，之后 `"$GH" api ...`；或把该目录加进 PATH 一次性解决。
