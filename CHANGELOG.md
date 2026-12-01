# Changelog

格式参照 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，
版本号遵循 [语义化版本](https://semver.org/lang/zh-CN/)。

## [未发布]

### Added

- 支持同时采集多台小爱音箱：设备页勾选几台就采几台，状态页分别显示每台的运行情况与错误
- 输出记录新增 `device` 字段（`name` / `miot_did` / `mina_id` / `hardware`），标明这句话是哪台音箱听到的
- HA 集成：音箱字段改为「小爱音箱」多选，按 `device.name` 自动匹配，哪台听到就在哪台先停、再说
- HA 集成：新增「还要接管米家设备」—— 勾上后单独开一屏米家设备清单，
  小爱确实控不了的型号、被 `switch_as_x` 包过一层的插件都能加进可接管清单
- HA 集成：新增可选的「补句用的播报实体」兜底 —— 音箱没进 HA 时用它说话（只补句、不打断）
- HA 集成：设置页会显示**采集器最近上报过哪些音箱**，照着选就不会选错

### Changed

- 逐台轮询，单台失败不再拖累其他音箱；连续重复的错误只记一次日志
- 台与台之间的间隔改为按「轮询间隔 ÷ 台数」自动分摊：设的间隔是每台的节奏，
  不再因为台数多而被稀释（原先固定 0.3 秒，5 台就慢到 2 秒以上）
- HA 集成的同句去重改为「8 秒内按归一化文本」判断（去标点、去尾部语气词），
  不再只比对紧邻的上一条：多台音箱同时听到同一句、中间夹了别的对话，都只接管一次
- HA 集成的 rid 去重按「音箱 + rid」计，不同房间同一句不会互相顶掉
- HA 集成：配置里的「可接管实体」默认排除米家设备（`xiaomi_home` / `miio` 等），
  不用再自己从列表里挑出去；只有 `switch_as_x` 这类判断不出归属的包装器会多走一屏确认
- HA 集成：原来要手填的「再说一句的实体」改成自动配对 —— 播报实体按同一台音箱的 `device_id`
  找 `xxx_play_text`（同设备的「播放控制」「执行文本指令」不会误用），只选音箱就行
- HA 集成：米家设备的取舍从「预筛掉、没有入口」改成「第一屏不列 + 勾开关后单开一屏挑」——
  同一个 step 里换 schema 时前端不一定会重新拉实体列表，改成换一屏后必然生效

### Fixed

- 点「停止采集」后，线程不再在退出前多睡 5~30 秒（状态页不再长时间显示「停止中」）
- 停止时正在跑的那一轮不再覆盖「实际周期」显示

<!-- 新改动写在这里，发布时改成 ## [x.y.z] - 日期 -->

## [0.3.0] - 2026-11-29

### Changed

- 项目更名为 **EchoRosetta**：仓库、镜像、容器名、发布包名、HA 集成 domain 全部改为 `echorosetta`
- 从 0.2.x 升级需要重新添加 HA 集成（webhook 地址会变），想保留原配置的做法见 README 的「升级」
- 界面与图标整体更新：logo、favicon、社交预览图、HA 集成图标

### Added

- `LICENSE`（MIT）、`CHANGELOG`、`CONTRIBUTING`、`SECURITY`
- GitHub Actions：语法校验 + 镜像构建冒烟
- Issue / PR 模板、`.editorconfig`

## [0.2.0] - 2026-11-29

### Added

- 状态页从最近的 JSONL 回填「今日入库」与「最后一条」，容器重启后不再空白
- 「关于」页：显示版本、代码目录、更新源
- 检查更新 / 一键升级 / 回滚：下载 → 校验 sha256 → 备份 → 覆盖 → 重启
- `/update/<文件名>` 静态出口，可直接把发布包放进 `data/update/dist/`
- `scripts/make_release.py` 打发布包并生成 `version.json`

### Changed

- 「累计采集 / 推送」改为「今日入库 / 本次推送」，语义更准确
- 去重集合与历史回填合并为一次文件扫描

## [0.1.1] - 2026-11-29

### Added

- HA 集成设置界面顶部显示只读的 Webhook 地址，便于复制
- 采集中 / 未采集时，「启动」「停止」按钮互斥可用
- 登录页按状态切换视图：未登录直接出码，已登录显示账号与「重新登录」
- 设置页「保存」按钮仅在内容改动后可点

## [0.1.0] - 2026-11-28

### Added

- 扫码登录、音箱列表、对话轮询与 rid 去重
- 输出到本地 JSONL / Webhook
- 网页管理界面：状态、登录、音箱、设置、日志
- 配套 Home Assistant 自定义集成：实体清单、二次确认、执行后回查

[未发布]: https://github.com/fanmr/echorosetta/compare/v0.3.0...HEAD
[0.3.0]: https://github.com/fanmr/echorosetta/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/fanmr/echorosetta/compare/v0.1.1...v0.2.0
[0.1.1]: https://github.com/fanmr/echorosetta/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/fanmr/echorosetta/releases/tag/v0.1.0
