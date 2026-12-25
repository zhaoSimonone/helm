# Helm (`agent-helm`) — 技术架构与本地适配规范

本文档记录了在宿主机（macOS arm64）实测验证通过的各 Coding Agent 存储路径、数据库 Schema、JSONL 格式与命令行接口，作为实施 Agent 开发的权威参考。

---

## 1. 技术栈选型（极简零重依赖）

- **后端语言**：Python 3.11+（优先仅使用标准库 `http.server` / `ThreadingHTTPServer`、`sqlite3`、`json`、`subprocess`、`threading`、`urllib`；或可选极简 `FastAPI + uvicorn`，若用标准库则零 `pip install` 开箱即跑，最推荐标准库实现）。
- **前端界面**：单文件原生 HTML + CSS + ES6 JS（`web/index.html`），不依赖 Node 构建链（无 Webpack/Vite）。
- **实时更新**：Server-Sent Events (`GET /api/events`) + 局部状态轮询兜底。
- **数据持久化**：本地 JSON 文件（`data/helm_state.json`、`data/checklists.json`、`data/audit.log`），写入采用 `.tmp` + `os.replace` 原子落盘。

---

## 2. 统一数据模型 (`providers/base.py`)

### 2.1 `UnifiedProject`
```python
@dataclass
class UnifiedProject:
    path: str                    # 规范化绝对路径，如 /Users/simon/Desktop/dev/code/games
    name: str                    # 目录名，如 games
    providers: list[str]         # 在该目录下存在会话的 agent 列表，如 ["codex", "qoder"]
    subdirs: list[str]           # 一级非隐藏子目录列表（供 games/* 这类多子项目选择）
    session_count: int
```

### 2.2 `UnifiedSession`
```python
@dataclass
class UnifiedSession:
    uid: str                     # 全局唯一键: "{provider}:{session_id}"
    provider: str                # "codex" | "myflicker" | "qoder" | "qoder-cn" | "workbuddy" | "minimax"
    session_id: str              # 原生会话 ID
    title: str                   # 展示标题（优先取短标题/用户首问摘要）
    cwd: str                     # 会话工作根目录
    status: str                  # "running" | "needs_choice" | "needs_confirm" | "completed" | "failed" | "idle"
    updated_at: float            # Unix 秒级时间戳
    turn_id: str                 # 当前最新回合标识（用于 L2 自动回复幂等去重）
    last_agent_message: str      # 最新一条助手回复全文（截断前可保留 8000 字符供详情查看）
    last_user_message: str       # 最新一条用户指令
    capabilities: list[str]      # ["read", "send", "spawn", "worktree"]
    extra: dict                  # 工具特有元数据（如 model, git_branch, rollout_path, queued_count）
```

### 2.3 `BaseProvider` 接口约定
```python
class BaseProvider(ABC):
    name: str

    @abstractmethod
    def discover_projects(self) -> list[str]:
        """返回该 Agent 已知的项目根目录路径列表"""

    @abstractmethod
    def list_sessions(self, limit: int = 50) -> list[UnifiedSession]:
        """扫描并返回统一格式的活跃会话（按 updated_at 倒序）"""

    @abstractmethod
    def get_session_messages(self, session_id: str, limit: int = 20) -> list[dict]:
        """获取指定会话最近 N 条对话消息 [{"role": "user|assistant", "text": "...", "ts": ...}]"""

    @abstractmethod
    def send_message(self, session_id: str, message: str, cwd: str | None = None) -> tuple[bool, str]:
        """向已有会话追加/排队发送指令，返回 (ok, detail)"""

    @abstractmethod
    def spawn_task(self, cwd: str, prompt: str, worktree: bool = False) -> tuple[bool, str]:
        """在指定目录新建会话并执行"""
```

---

## 3. 各 Agent 适配器实测规范（宿主机真实路径）

### 3.1 `CodexAdapter` (`providers/codex_adapter.py`)

- **CLI 可执行文件**：
  `/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex`
- **数据源 1 — 项目目录列表**：
  `~/.codex/.codex-global-state.json`
  - 字段 `local-projects`（dict，每个 value 含 `name`, `rootPaths: [...]`）
  - 字段 `electron-owner-value:electron-saved-workspace-roots:signed-out`（list of paths）
  - 以及 `state_5.sqlite` 中 `threads.cwd` 的去重集合
- **数据源 2 — 会话列表 (`~/.codex/state_5.sqlite`)**：
  - 重要：**必须以 `file:/Users/simon/.codex/state_5.sqlite?mode=ro` URI 只读打开（带 `timeout=5` 重试），禁止使用 `immutable=1`**，否则会读不到 `-wal` 中的最新写入。
  - 核心表 `threads` 字段：
    - `id` (TEXT)
    - `name` (TEXT，用户在桌面侧栏看到的中文短标题，如 `推荐热门2D小游戏风格`；若为空则 fallback 到 `title` 前 40 字)
    - `title` (TEXT，完整首条 prompt)
    - `cwd` (TEXT，所属项目文件夹)
    - `archived` (INTEGER，`0` 为未归档)
    - `updated_at` (INTEGER，Unix 秒级时间戳)
    - `rollout_path` (TEXT)
    - `model` (TEXT), `git_branch` (TEXT)
- **数据源 3 — 回合状态与消息 (`~/.codex/thread_history_1.sqlite`)**：
  - 核心表 `thread_turns`：
    ```sql
    SELECT turn_id, status, started_at, completed_at
    FROM thread_turns
    WHERE thread_id = ?
    ORDER BY COALESCE(completed_at, started_at) DESC
    LIMIT 1
    ```
    - `status` 常见值：`"inProgress"`（对应 `running`）、`"completed"`、`"failed"`。
  - 核心表 `thread_items`：
    ```sql
    SELECT item_type, item_json, created_at_ms
    FROM thread_items
    WHERE thread_id = ? AND item_type IN ('userMessage', 'agentMessage')
    ORDER BY rollout_ordinal DESC
    LIMIT 20
    ```
    - `json.loads(item_json).get("text")` 或 `content` 提取文本。
  - 队列检查 (`~/.codex/queue_1.sqlite`)：查询 `queued_items` 可确认是否有尚未消费的排队消息。
- **发送消息（续发已有会话）**：
  ```bash
  /Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex \
    queue --resume --thread <session_id> -C <cwd> --message "<message>"
  ```
  - 说明：`--resume` 会在入队后尝试唤醒本地 app-server 立即消费；若后台需要检测新 turn 是否启动，可轮询 `thread_turns`（参考原 `watch_codex_threads.py` 等待最多 45s）。
- **新建任务**：
  ```bash
  # 后台非阻塞启动（将 stdout/stderr 重定向到 data/logs/<task_id>.log）
  /Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex \
    exec -C <cwd> [--worktree] --skip-git-repo-check "<prompt>"
  ```

---

### 3.2 `MyFlickerAdapter` (`providers/myflicker_adapter.py`)

- **CLI 可执行文件**：
  `/Users/simon/.nvm/versions/node/v22.22.1/bin/myflicker`（或 `/Applications/MyFlicker.app/Contents/Resources/bin/flick`）
- **数据源 (`~/.myflicker/projects/<project-slug>/<session_id>.jsonl`)**：
  - 路径示例：`~/.myflicker/projects/users-simon-desktop-dev-code-kwaishop-trade-workspace-v3/5c5d7001.jsonl`
  - JSONL 关键记录结构：
    - 用户消息：`type == "message"`, `role == "user"`, `content`（str 或 list），`timestamp`（ISO8601），`sessionId`，`gitBranch`
    - 助手消息：`type == "message"`, `role == "assistant"`, `content`（list of `{"type": "text", "text": "..."}` 或 `text` 字段）
    - 回合结束标志：`type == "message"`, `role == "synthetic"`, `metadata.type == "turn_duration"`
  - 状态判定：
    - 若文件末尾（最后 3 行内）存在 `metadata.type == "turn_duration"`，或最后一条有效对话已结束且无活跃进程 → `completed`；
    - 若文件 mtime 在 15 秒内活跃增长且末尾是工具调用/无 `turn_duration` → `running`。
  - 工作目录还原：可优先读取 `~/.myflicker/local-store/client-daemon/discovery.json` 或结合 JSONL 目录 slug 与本机存在的真实路径映射还原 `cwd`。
- **发送消息（续发已有会话）**：
  ```bash
  /Users/simon/.nvm/versions/node/v22.22.1/bin/myflicker \
    -r <session_id> -q "<message>" --cwd <cwd> --output-format stream-json
  ```
- **新建任务**：
  ```bash
  /Users/simon/.nvm/versions/node/v22.22.1/bin/myflicker \
    -q "<prompt>" --cwd <cwd> --output-format stream-json
  ```
  - 注意：`spawn_task` 与 `send_message` 建议以后台异步子进程执行并将输出写入 `data/logs/`，避免阻塞 HTTP 请求。

---

### 3.3 `QoderAdapter` (`providers/qoder_adapter.py`)

同时支持 **`qoder`**（`~/.qoder`）和 **`qoder-cn`**（`~/.qoder-cn`）两个实例：

- **数据源 (`~/.qoder/projects/<slug>/<session_id>.jsonl` 与 `~/.qoder-cn/projects/<slug>/<session_id>.jsonl`)**：
  - 首行（或包含 `type == "workspace-directories"` 的行）：`directories: ["/Users/simon/Desktop/dev/code/OpenMontage"]`（直接提供精准的 `cwd`！）。
  - 运行配置行：`type == "runtime-config"`, 含 `model`, `timestamp`。
  - 用户/助手消息：`type == "user"` / `type == "assistant"`，内含 `message.content`、`cwd`、`sessionId`、`timestamp`。
  - 活跃叶子标记：`type == "active-leaf"`。
- **能力标识**：
  - Qoder 目前桌面客户端未暴露公开的无头 `queue` CLI；
  - `capabilities = ["read"]`（若后续配置了 AppleScript / 窗口粘贴或官方 CLI 入口，可直接扩展 `send_message`），在面板上提供「只读实时监控 + 进度展示 + 一键复制续发指令 / 打开所在项目目录」。

---

### 3.4 `WorkBuddyAdapter` (`providers/workbuddy_adapter.py`)

同时扫描 **`~/.workbuddy-ai/projects/*/*.jsonl`** 与 **`~/.workbuddy/*/projects/*/*.jsonl`**：

- **CLI 可执行文件**：
  `/Applications/WorkBuddy AI.app/Contents/Resources/app.asar.unpacked/cli/bin/codebuddy`
- **数据源 (`~/.workbuddy-ai/projects/<slug>/<session_id>.jsonl`)**：
  - 消息记录：`type == "message"`, `role == "user" | "assistant"`, `content`（包含 `input_text` / `output_text` / `text`）, `cwd`, `timestamp`（毫秒）。
  - 快照记录：`type == "file-history-snapshot"`, `cwd`。
  - 工具调用：`type == "function_call"`。
- **能力标识**：支持只读状态追踪与通过 `codebuddy` CLI 扩展调度。

---

### 3.5 `MiniMaxAdapter` (`providers/minimax_adapter.py`)

- **数据源 (`~/.minimax/v2/sqlite/runtime-state.sqlite`)**：
  - 核心表 `local_runtime_sessions`：字段 `session_id`, `title`, `workspace_dir`, `status`, `archived`, `history_relative_dir`, `updated_at_ms`。
  - 主要用于面板展示总控会话状态与最近决策记录。

---

## 4. 看护引擎与自动判定逻辑 (`WatchEngine`)

完全兼容并升级原 `/Users/simon/.minimax/sessions/mvs_cbadc6b01fab40e08f2273bbe89b6bca/workspace/watch_codex_threads.py` 中的规则：

### 4.1 自动分类正则
1. **选择题拦截 (`CHOICE_PATTERNS`)** — **命中则绝对不自动回复，置为 `needs_choice`**：
   - `(选|挑|选哪|哪一个|哪一版|哪版|还是).{0,25}(A|B|C|甲|乙|丙)\s*[「\"']`
   - `(A|B|C)\s*[、/,，]\s*(B|C|A)`
   - `[选挑].{0,6}(A|B|C)\s*[和与/]\s*(A|B|C)`
   - **增强**：同时尝试用正则提取选项摘要（如 `A: ...`, `B: ...`, `C: ...`）返回给前端渲染成一键点击按钮。
2. **安全确认自动推进 (`AUTO_PATTERNS`)** — **仅在 L2/L3 档位且未命中 `CHOICE_PATTERNS` 时自动回复**：
   - `回复\s*[「『“"']?\s*OK\s*[」』”"']?`
   - `建议\s*确认` / `(等待|待|等你|请您?|烦请)\s*确认` / `待你确认` / `等你确认` / `需要(你|您)?确认`
   - `确认\s*(这版|这套|这批|本版|该版|此版|上述|以上|整屏|画面|美术)`
   - `回复\s*[「『“"'：: ]*\s*(确认|继续|可以|好的?|行)\s*[」』”"']?`
   - `(继续|推进|下一步|开始).{0,12}(吗|嘛|？|\?)`
   - 默认自动回复语：`"确认，按你推荐的方案继续推进下一步。"`（支持按会话自定义）。

### 4.2 卡死与 502 自愈 (`Stall Guard`)
- 当某被看护的 Codex 会话处于 `inProgress` 且对应 rollout 文件超过 `dead_timeout_sec`（默认 600s）无字节增长，或 Turn 状态为 `failed` 且错误含 `502` / `Bad Gateway` / `timeout`（未超过最大重试次数 3 次）：
  - L2/L3 模式下自动调用 `send_message` 发送 `"刚才执行因超时或上游波动中断，请从断点继续完成当前任务。"`，并记录审计日志。

### 4.3 L3 验收官代理钩子 (`QA Hook`)
- 支持针对项目配置验收命令与回调 Webhook/脚本：
  - 示例（`games` 目录）：自动运行 `node /Users/simon/Desktop/dev/code/games/.codex/ks-yoola-devkit/scripts/validate-package.mjs --dir <game_dir> --mode package`；
  - 校验通过与否直接写回 `helm_state.json` 并在卡片上显示 `passed: true (0 errors, N warnings)`。

---

## 5. HTTP API 契约 (`helm_server.py`, 默认 `127.0.0.1:8765`)

| 方法与路径 | 说明 | 核心参数 / 返回 |
| :--- | :--- | :--- |
| `GET /` | 返回 `web/index.html` | HTML 页面 |
| `GET /api/overview` | 一次性拉取全量状态（首屏与定时同步） | `{projects, sessions, checklists, stats, audit_recent}` |
| `GET /api/sessions/<uid>/detail` | 详情抽屉数据 | `{session, messages, recent_images, git_summary}` |
| `GET /api/fs/dirs?path=<dir>` | 本机文件夹浏览器 & 子目录列表 | `{current, parent, dirs: [{name, path, has_project_md}]}` |
| `POST /api/watch` | 修改会话看护配置 | `{uid, level: "off"|"L1"|"L2"|"L3", auto_reply_text?}` |
| `POST /api/send` | 向已有会话发送/快捷回复 | `{uid, message, checklist_ids?: []}` |
| `POST /api/spawn` | 派发新任务（新建会话） | `{provider, cwd, subdir?, prompt, worktree?, watch_level?, checklist_ids?: []}` |
| `POST /api/broadcast` | 跨会话群发指令 / 避坑规范 | `{uids: [], message, checklist_ids?: []}` |
| `POST /api/verify` | 触发项目校验脚本（如 Yoola validate） | `{uid, subdir?}` -> `{passed, errors, warnings, raw}` |
| `GET /api/checklists` / `POST` | 读取或新增避坑经验预设 | `[{id, title, content, tags}]` |
| `GET /api/events` | SSE 实时推送事件流 | `session_updated`, `needs_choice`, `auto_replied` |

---

## 6. 避坑经验库默认种子 (`data/checklists.json`)

初始化时预置用户过往实战沉淀的 4 条核心经验（支持在页面增删改）：
1. **`android-blue-screen`**：`安卓真机防蓝屏：检查 WebGL/Canvas 上下文创建、纹理尺寸上限与资源异步加载异常兜底。`
2. **`android-fps-budget`**：`安卓低端机帧率优化：控制同屏粒子与阴影滤镜开销，避免每帧重复离屏渲染，保证稳定 30~60fps。`
3. **`yoola-hide-debug`**：`Yoola 平台打包规范：平台运行时模式下必须隐藏 #debug-capsule、#debug-rotate 与 vConsole 等调试浮层（0x0 / display:none），仅本地调试保留。`
4. **`yoola-save-toast-and-difficulty`**：`体验与变现规范：避免「本次进度暂未保存」提示条常驻不消失；后几关需显著拉开难度梯度以引导玩家看激励视频获取攻略。`
