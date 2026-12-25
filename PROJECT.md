# Helm (`agent-helm`) — 轻量级多 Agent 舰队管理与协同平台

> **定位**：不重造 Electron 壳子、不自建云端网关，以 **MiniMax Code** 为多端远程总控（手机端 / 多电脑端 / 定时任务 / 浏览器验收官），以 **Helm** 为本地调度与状态中枢，统一纳管 **Codex、MyFlicker、Qoder、Qoder CN、WorkBuddy / WorkBuddy AI** 等本地 Coding Agent 的任务派发、三泳道监控、分级自动看护（L1/L2/L3）与跨会话经验广播。

---

## 1. 背景与要解决的核心痛点

当前通过 MiniMax Code 单一线性会话（如《查看 codex 任务运行情况》）人工/脚本盯梢多个底层 Agent 时存在四大痛点：

1. **配置硬编码，增减会话繁琐**：每次新增或暂停盯梢一个会话，都要修改 Python 脚本里的硬编码字典、杀进程、改状态文件并重启看护。
2. **线性聊天框信息过载**：多个游戏/工程项目的进度轮询、试玩截图、校验日志全混在同一条聊天记录里，查找某个项目的状态成本极高。
3. **跨会话决策与避坑同步成本高**：如“安卓蓝屏、低端机帧率、平台模式下隐藏 `#debug-capsule` 与 `vConsole`”等经验无法一键同步到其他在跑会话和策划池，只能手工逐个转述。
4. **多工具割裂**：日常同时使用 Codex、MyFlicker、Qoder / Qoder CN、WorkBuddy，缺少统一的视角与控制界面。

---

## 2. 核心设计原则（四不四要）

- **四不**：
  1. 不打包几百 MB 的重型 Electron 桌面端（参考 `stablyai/orca` 的能力拆解，但保持极简）；
  2. 不自建远程中继与鉴权网关（多端远程访问与手机协同直接复用 MiniMax Code 生态或局域网/Mini App）；
  3. 不侵入修改各 Agent 桌面端或 CLI 源码；
  4. 不向主聊天框持续刷屏输出轮询废话。
- **四要**：
  1. **原生数据零拷贝**：直接只读解析本机各工具的 SQLite 与 JSONL 会话文件；
  2. **三泳道行动视图**：按“需不需要人介入”分泳道，而不是按时间线堆叠；
  3. **三级联动派单**：严格贴合用户习惯，支持 `选 Agent → 选项目文件夹(含浏览本地目录) → 选已有会话 / 新建会话 → (可选)限定子目录`；
  4. **分级看护（L1/L2/L3）**：把“机械确认”与“智能试玩验收”彻底解耦。

---

## 3. 交互与界面规范

### 3.1 桌面端 Web 控制台（对标 Orca 核心工作台，零构建单页 HTML）

- **顶部全局栏**：
  - 统计胶囊：`待拍板` / `自动推进中` / `待验收` / `运行中`
  - Agent 筛选标签：`All` | `Codex` | `MyFlicker` | `Qoder / CN` | `WorkBuddy` | `MiniMax`
  - 动作按钮：`+ 新建派单`、`群发避坑广播`
- **左侧项目文件夹树**（1:1 还原 Codex 左侧栏习惯）：
  - 自动聚合各工具的根目录（如 `games`、`kuibu-notes`、`auto-code`、`kwaishop-industry-ai-ops` 等），点击某文件夹可过滤右侧卡片。
- **主区域：三泳道行动看板**：
  1. **第一泳道：等你拍板 (`needs_attention`)** — 置顶高亮
     - 触发条件：Agent 回复出现 A/B/C 多选项（`CHOICE_PATTERNS`）、执行失败（`failed`）、或等待人工关键拍板。
     - 卡片快捷交互：直接提取或提供 `[选 A]`、`[选 B]`、`[选 C]`、`[按推荐方案继续]` 按钮，点击后毫秒级投递至目标会话。
  2. **第二泳道：自动驾驶中 (`autopilot`)** — 紧凑展示
     - 开启 L2 看护且正在运行或自动推进的会话，展示最近 Turn 状态、运行时长与最后一行摘要，不打扰用户。
  3. **第三泳道：待深层验收 / 已归档 (`ready_or_done`)**
     - 开发完成待验收或已暂停看护的会话。针对 `games/*` 等带校验脚本的项目，卡片直接提供 `[运行包校验]`、`[唤起 MiniMax 试玩/提审]` 按钮。
- **右侧详情抽屉**：
  - 点击任意卡片滑出，包含：最近 10 轮对话气泡、工作区最新图片预览（自动扫描对应 `cwd` / 子目录下近期生成的 `.png` 如对比图/截图）、Git `git status` / `git diff --stat` 摘要、看护档位切换（L1/L2/L3）与快捷回复输入框。

### 3.2 三档看护与托管模式（L1 / L2 / L3）

每个被纳管的会话均可独立切换看护档位：

| 档位 | 名称 | 适用场景 | 行为定义 |
| :--- | :--- | :--- | :--- |
| **L1** | 仅监控 (`observe`) | 用户正在手动和 Agent 讨论方案 | 只实时同步最新状态与对话，后台绝不自动回复。 |
| **L2** | 自动推进 (`auto_confirm`) | 明确的多阶段长任务、刷课、按策划开发 | 后台每 10~15 秒巡检：匹配“回复 OK / 确认后继续”等正则时自动回复推进；遇到 502 中断或进程停滞超时时自动唤醒续跑；遇到 A/B 选择题自动暂停并挂入【等你拍板】泳道。 |
| **L3** | 验收官代理 (`qa_delegate`) | 需试玩、包校验、或按偏好自动决策 | 当任务完成一轮或待确认时，先运行本地校验脚本（如 `validate-package.mjs`），再通过回调/脚本触发 MiniMax Code 独立验收会话执行深度验证并回报结果。 |

### 3.3 派单定位器设计（文件夹 → 会话 → 子目录）

1. **选择 Agent**：Codex / MyFlicker / WorkBuddy（Qoder 若无无头 CLI 则提供状态跟踪与剪贴板/提示注入）。
2. **选择项目文件夹**：下拉列出所有已知项目根目录 + `浏览本机目录...` 选择电脑任意路径。
3. **选择目标会话**：`+ 在该文件夹下新建会话` 或选择该文件夹下已有的活跃会话（显示中文短标题如 `推荐热门2D小游戏风格`、`完成一笔画救援任务`）。
4. **限定子文件夹（可选）**：自动扫描父文件夹下一级子目录（如 `games/` 下的 `one-stroke-rescue`、`poetry-in-ink`、`fridge-fit` 等）。
   - **重要约束**：给 Codex 派单时，`-C` 仍传入父目录（例如 `/Users/simon/Desktop/dev/code/games`），确保新会话自动归属在 Codex 左侧栏同一个项目文件夹分组下；同时自动在 Prompt 头部注入子目录锁定约束与 `PROJECT.md` 读取指令。
   - 支持勾选 **Git Worktree 隔离**（多 Agent 赛马/并发防冲突）。
5. **绑定避坑经验包（Checklists）**：可多选预设经验（如安卓蓝屏排查、帧率预算、隐藏 `#debug-capsule`），自动追加到发送文本末尾。

### 3.4 手机端 / 远程 CLI 交互（`helm`）

提供统一 CLI `./helm`（返回可读文本或 `--json`），让手机端的 MiniMax Code 一句话就能操作整套系统：
- `helm status [--json]`：输出当前三泳道汇总（特别是【等你拍板】的编号列表）；
- `helm reply <index_or_uid> "<message>"`：按编号快速回复（如手机回复“1选B”）；
- `helm watch <uid> --level L1|L2|L3`：动态开关某会话的看护档位；
- `helm dispatch --agent codex --cwd <dir> [--subdir <name>] [--thread <id>] --prompt "<text>"`：远程派单；
- `helm broadcast --uids <u1,u2> --checklist <id>`：跨会话群发避坑规则。

---

## 4. 实施里程碑与 Review 验收标准

建议实施 Agent 按以下 4 个阶段交付，每个阶段产出可独立验证：

- **Phase 1：基础骨架与多 Agent 只读汇聚 (`providers/` + `helm_server.py`)**
  - 完成 `BaseProvider` 抽象与 Codex、MyFlicker、Qoder/Qoder CN、WorkBuddy、MiniMax 适配器；
  - `GET /api/projects`、`GET /api/sessions` 能准确返回本机真实活跃会话（Codex 需显示中文短标题 `name` 和正确分组 `cwd`）。
- **Phase 2：派单投递、群发与文件浏览 API**
  - 打通 Codex (`codex queue --resume` / `codex exec -C`)、MyFlicker (`myflicker -r -q` / `-q`)、WorkBuddy (`codebuddy`) 的真实指令投递；
  - 打通 `GET /api/fs/dirs`（本机目录与子目录扫描）及 `checklists.json` 预设管理。
- **Phase 3：L1/L2/L3 后台看护引擎与 `helm` CLI**
  - 完整继承并重构原有 `watch_codex_threads.py` 的 `AUTO_PATTERNS`、`CHOICE_PATTERNS` 与幂等状态记录（防重复回复同一 Turn）；
  - 集成防卡死/502 续跑检测（`stall_guard` 逻辑）；
  - 实现 `./helm` 命令行与 SSE 实时推送。
- **Phase 4：Orca 风格轻量单页前端 (`web/index.html`)**
  - 零第三方构建工具（纯原生 HTML/CSS/JS，支持响应式手机端布局与浅/深主题）；
  - 完成三泳道看板、左侧项目树、三级联动派单弹窗、右侧对话/图片/Diff 抽屉、避坑预设群发弹窗；
  - 提供一键启动脚本 `start.sh`（默认监听 `127.0.0.1:8765`，支持参数改端口或局域网绑定）。

### 最终 Review 检查清单
1. 不破坏、不篡改 `~/.codex`、`~/.myflicker`、`~/.qoder`、`~/.workbuddy-ai`、`~/.minimax` 任何原始数据库文件（读取必须用 `mode=ro` 只读 URI，决不能使用 `immutable=1` 导致忽略 `-wal`）。
2. Codex 发送消息必须先做防重入幂等判断（`handled[uid] == turn_id` 绝不重复发送）。
3. 严禁硬编码单一项目路径或会话 ID，新增其他 Agent 只需在 `providers/` 下新增一个适配器文件并注册即可。
4. 页面在桌面浏览器和手机浏览器下均可正常点按操作，无控制台报错。
