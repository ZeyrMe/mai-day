# 麦的一天（麦麦生活日程）

让麦麦拥有真实的日常生活作息与时间安排：内置学生、上班族、夜猫子等周模板，支持时间波动、午睡、热聊延睡、主动早晚安与日程冲突查询；夜间睡眠自动将 QQ 群聊回复频率归零（保留消息与记忆学习），醒来自动回顾错过聊天，支持白名单与 WebUI 时间线预览。

![Version](https://img.shields.io/badge/version-0.4.0-brightgreen)
![MaiBot](https://img.shields.io/badge/MaiBot-1.4.8%2B-2f81f7)
![SDK](https://img.shields.io/badge/SDK-2.23.0-0e8a16)
![Python](https://img.shields.io/badge/Python-3.12%2B-3776ab)
![Standalone](https://img.shields.io/badge/独立运行-支持-blue)
![License](https://img.shields.io/badge/License-MIT-lightgrey)

| 项目 | 说明 |
|---|---|
| 当前版本 | `0.4.0` |
| 兼容范围 | MaiBot `1.4.8+` / SDK `2.23.0` |
| 额外依赖 | 无额外第三方依赖 |
| 问题反馈 | [GitHub Issues](https://github.com/ZeyrMe/mai-day/issues) |

## 功能介绍

- **灵活的日常作息**：内置学生党、上班族、夜猫子、松弛宅家与自定义 5 套周模板；日程块区分固定（`locked`）、常规（`soft`）与空闲（`open`），支持按波动档位产生自然的早晚浮动与午睡。
- **今日意图与阶段故事（可选）**：默认关闭，可在配置或生活台按需开启。每天换日时可结合人设与当天历法仅为空闲 `open` 时段生成今日意图，长于两小时的块可自然拆成 1–3 段；主要时段结束后可依据联动事件与近况自动补写简短的生活经过，也可以在生活台手动编辑锁定或随时补写。
- **近期与远期档期查询**：未来 7 天内按实际每日日程检查精确空档；第 8 天至 365 天结合调休情况、周模板与已确认约定推断忙碌或空闲趋势，协助对话提前约时间。
- **夜间安静不丢记忆**：入睡时将群聊发言频率调至 `0.0`，不停止接收消息和学习记忆，并撤下回复、表情、戳人等外发工具。
- **睡醒消息回顾**：睡眠期间若群内有效真人消息超过阈值（默认 99 条），醒来后自动用轻量模型梳理错过的话题写入上下文。
- **弹性延睡与冲突检查**：快到睡点仍在热聊时可适当延后入睡并在次日补觉；被邀约时能根据固定日程判断是否需要协商改期。

## 效果示例

- 进入睡眠时段后群聊频率降为 `0.0`，群消息和记忆照常收录。醒来时若期间错过至少 99 条真人讨论，麦麦会自动补一份简短回顾。
- **有事少说、约时间看档期**：上班或上课（`locked`）时段发言频率自动降低，被约在冲突时间时会根据 `check_availability` 返回建议改期或给出空闲时段。

## 如何使用

1. **安装插件**（无额外第三方依赖，二选一即可）：
   - 从 MaiBot WebUI 插件市场搜索 **麦的一天** 一键安装，或直接克隆到宿主 `plugins/` 目录并重启：
     ```bash
     cd /path/to/MaiBot/plugins
     git clone https://github.com/ZeyrMe/mai-day.git
     ```
2. 打开 **麦的一天** 配置页，选择符合人设的 **作息模板**，确认 **夜间安静** 设置后，再打开 **启用生活状态**。新安装默认关闭，旧实例升级保留原来的开关状态。
3. 如需设置一直静音学习的观察群或主动早晚安对象，展开高级设置填写 **纯观察静默群** 与 **主动问候目标**；点击顶部 **刷新今日时间线图** 可预览今日安排。

## 使用前注意

- **与旧版 `mai-life` 互斥**：若此前装过旧版 `maibot-community.mai-life`（或 `MaiLifeSuite` 中的日程模块），请先在插件管理中禁用旧插件，避免两个日程插件同时修改发言频率或注入重复日程。本插件不会读取或修改旧插件数据。
- 睡眠时段内会写入并读回群聊倍率 `0.0`。Planner 钩子最多等待静音操作 0.5 秒，随后撤下回复、表情、戳人、贴表情、转发与开私聊工具并继续规划。私聊和 Focus 仍可能触发模型调用，Replyer 和发送前钩子会拦截普通回复。插件在 `frequency-leases.json` 中记录倍率，启动时只恢复仍与上次写入一致的值。
- **第三方插件的直接动作不在本插件范围内**：本插件只撤下模型可调用的外发工具。智能戳、适配器等插件若自行调用 OneBot 动作（戳人、给消息贴表情），不经过这些工具，也不经过普通发消息守卫，睡眠期间仍可能发生；需要这些插件自行判断作息状态。频率协调失败会显示在状态控件与 `panel_snapshot.frequency_errors`，并限频输出警告。
- 记忆学习、显式授权的到点提醒或管理命令、已启用的资讯整理和生活故事仍按配置运行。使用 MaiBot 1.4.8 时，跨插件生活台和服务消息来源需要套件的 `tools/patch_host_linkage.py` 宿主补丁。`panel_snapshot` 和 `panel_action` 仅供获准的生活台使用。服务输出需匹配会话、一次性授权编号及精确文本或图片内容摘要，观察群始终禁止发送。
- 睡醒回顾和主动问候按会话分别处理，失败后依次等待至少 1、2、4 分钟，最多尝试 4 次。回顾进度保存在 `life.json`，下次睡眠开始时停止上次重试。问候只在本轮 `greeting_window_minutes` 内重试，重启后不补发。失败重试会复用已生成的问候语，发送回执超时仍可能造成重复送达。
- 每天清理三天前的会话路由、回顾记录与分享冷却，保留近期活跃路由，最多保留 `scope.max_tracked_streams` 条。丢失路由的群会在下一轮协调时交还倍率。
- **管理员权限**：`/日程` 与 `/唤醒` 命令需要管理员权限，可将 QQ 号填入本插件或 `mai-circle` 的 `admins`（两处均留空时仅可通过 WebUI 控制台的 **临时唤醒** 按钮操作）。
- **延睡异常实例升级**：更新插件并重新加载后，会自动按原计划的最晚入睡时间、补觉上限和刚性安排收窄旧版异常睡眠覆盖；已过正常起床时间时恢复清醒并走正常睡醒回顾流程。修复会输出警告，并在生活事件中保留修复前后的覆盖值，不删除原计划或历史事件。部署前请备份插件数据目录中的 `life.json`；回滚代码时可同时还原备份（会丢失备份之后的新动态）。历史已跳过的阶段故事不会自动补齐，可在生活台手动补写。

<details>
<summary>config.toml 配置示例</summary>

```toml
enabled = true
preset = "student"                                   # student | worker | night_owl | relaxed | custom
volatility_level = "natural"                         # fixed | calm | natural | chaotic
sleep_silence = true
good_morning_mode = "passive_hint"                   # off | passive_hint | proactive
good_night_mode = "passive_hint"

[catchup]
enabled = true
min_messages = 99

[weights]
enabled = true

[[passive_observation_groups]]
platform = "qq"
group_id = "111222333"

[[admins]]
platform = "qq"
user_id = "987654"
```

</details>

## 配置说明

| 配置项 | 默认值 | 说明 |
|---|---|---|
| `preset` | `"worker"` | 周作息模板，节假日与补班日会自动联动 `mai-calendar` 切换 |
| `volatility_level` | `"natural"` | 四档日常波动设置，不会改变 `locked` 固定日程与最晚入睡时间 |
| `sleep_silence` | `true` | 夜间安静开关：入睡后把群聊频率调成 `0.0`，醒来自动恢复原值 |
| `nap` | 默认关闭 | 高级设置：午睡时间窗口、概率、时长与是否仅欠觉时触发 |
| `catchup` | 门槛 `99` | 高级设置：睡醒消息回顾配置，过滤其他 Bot 后达标才触发摘要 |
| `weights` | `enabled = true` | 高级设置：清醒时段根据日程忙闲与 `mai-circle` 关系调节群聊频率 |
| `daily_polish` | 默认关闭 | 高级设置：只规划空闲块，可配置近期基调 `mood_hint`；长块拆分后每段至少 30 分钟且连续铺满原时段 |
| `low_energy` | 默认关闭 | 高级设置：独立低精力窗口，默认 13:30–15:30（支持跨午夜），频率乘 0.75；每窗口最多提示 2 轮，提示留空仅调频 |
| `hint_chars` | `60` | 高级设置：当前活动与意图的背景上限，最多 120 字；临睡提示每晚最多 2 轮且首轮后 15 分钟停止 |
| `story_backfill` | 默认关闭 | 高级设置：主要时段结束后自动用模型补写一条简短生活经过 |

## 命令与工具

| 类别 | 名称 / 格式 | 说明 |
|---|---|---|
| 对话工具 | `query_today_schedule(scope, start, end, event_text)` | 查询今日安排与当前状态、检查时间段是否有空，或记录临时日程变化 |
| 管理命令 | `/日程 + HH:MM[-HH:MM] <内容> [locked\|soft\|open]` | 向今天追加一条临时日程并重算空档（需管理员） |
| 管理命令 | `/唤醒` | 临时唤醒 Bot 一段时间（默认 15 分钟，需管理员） |
| WebUI 控件 | `刷新今日时间线图` / `临时唤醒` / `刷新今日未来软安排` | 渲染当天剩余日程图片、手动唤醒或重排未来非固定时段 |

<details>
<summary>开发与自检</summary>

```bash
python3.13 -m venv .venv
.venv/bin/python -m pip install --require-hashes -r .github/requirements-ci.txt
.venv/bin/python scripts/check.py
```

</details>

## 联动与同系列插件

本插件可单独使用；与同系列插件一起安装时会自动联动：

- **搭配 `mai-calendar`**：自动读取当日放假/补班判断切换工作日或周末作息，同步 `self` / `mutual` 待办到当天日程表并在主动早晚安与作息氛围中结合当日节日名称；支持查询近 7 天精确档期与 365 天内远期规律档期，睡眠时段仍允许正常发出到点待办提醒。
- **搭配 `mai-profile`**：每天生成新日程时自动读取公开的 `routine_note`（作息习惯）作为参考。
- **搭配 `mai-circle`**：清醒期间结合近期发言人的关系权重调整群聊发言频率，与其他插件切换接管时自动保留并恢复原本的发言频率设置；过滤其他 Bot 不触发延睡和睡醒回顾计数；生效范围与管理员名单支持继承或 `@set:` / `@tag:` 引用。
- **搭配 `mai-insights`**：自动把见闻插件里的 `observe_groups` 纳入统一的静音管理范围；为空闲分享提供发送窗口协调与冷却控制，确认送达后记入生活动态；同时放行 `/总结` 与定时总结输出。

同系列插件：

- [麦设（麦麦人设扩展）](https://github.com/ZeyrMe/mai-profile) — 分栏/正文双模式人设与追问松口控制
- [群关系（麦麦人物标识与好感度）](https://github.com/ZeyrMe/mai-circle) — 人物标签、动态好感度与公共集合
- [麦记（麦麦日历与待办提醒）](https://github.com/ZeyrMe/mai-calendar) — 节假日调休自动同步、农历节气与待办提醒
- [更好的麦麦联网搜索](https://github.com/ZeyrMe/better-search) — 免配置开箱可用的多源联网搜索与正文抓取
- [麦麦见闻（资讯订阅与群聊总结）](https://github.com/ZeyrMe/mai-insights) — RSS 与观察群订阅、空闲分享与客观总结
- [麦的一天（麦麦生活日程）](https://github.com/ZeyrMe/mai-day) — 日常作息模板、夜间安静与睡醒消息回顾
