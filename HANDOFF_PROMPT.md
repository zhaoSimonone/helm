# Helm 实施交接指南（可直接复制发给实施 Agent）

你可以把下面虚线框内的提示词完整复制，发给任意 Codex / Claude Code / MiniMax Code / MyFlicker 会话，让它直接基于设计文档完成编码与本地启动；完成后再回到当前会话让我帮你做整体 Code Review 与体验验收。

---

```text
请接手 /Users/simon/Desktop/dev/code/helm/ 目录下的「Helm (agent-helm)」项目开发。

1. 先完整阅读以下两份设计文档：
   - /Users/simon/Desktop/dev/code/helm/PROJECT.md
   - /Users/simon/Desktop/dev/code/helm/ARCHITECTURE.md

2. 严格遵循轻量级架构约束：
   - 后端使用 Python 3 标准库（ThreadingHTTPServer + sqlite3 + json + subprocess + threading），不引入重型框架和复杂构建工具；
   - 前端使用单文件 web/index.html（原生 HTML/CSS/ES6 JS，支持桌面与手机响应式，不要 emoji，界面精致干练、支持明暗主题变量）；
   - 所有对 ~/.codex/*.sqlite 的读取必须使用只读 URI（mode=ro，严禁 immutable=1），绝不篡改任何第三方 Agent 的原始数据库或日志；
   - 在实现 providers/ 下的适配器前，先在只读模式下核对一次本机真实样本数据，确保兼容 Codex（含中文短标题 threads.name 与 cwd 分组）、MyFlicker、Qoder、Qoder CN、WorkBuddy AI 与 MiniMax Code；
   - 完整实现三泳道看板（等你拍板 / 自动驾驶中 / 待验收与归档）、左侧项目文件夹树、三级联动派单器（选 Agent -> 选项目文件夹/浏览本机目录 -> 选已有或新建会话 -> 可选限定子目录如 games/* + 勾选避坑预设）、L1/L2/L3 看护引擎（完整兼容 AUTO_PATTERNS / CHOICE_PATTERNS 与防重复回复幂等校验）、以及 ./helm CLI（支持 status / reply / watch / dispatch / broadcast）。

3. 完成后请自测：
   - 验证 python3 语法检查与适配器单元测试（只读解析本机真实会话数、标题、目录映射）；
   - 启动 helm_server.py（默认 127.0.0.1:8765）并验证 /api/overview、/api/fs/dirs、/api/sessions/<uid>/detail、./helm status --json 全部返回正确；
   - 用 Playwright 或无头浏览器检查 web/index.html 页面渲染、筛选、弹窗与详情抽屉无 JS 报错；
   - 注意：测试发消息/派单接口时不要向用户正在审核中的生产游戏线程乱发真实消息，使用 mock 或 dry-run/单元测试验证发送逻辑。

现在开始分模块实施，完成后输出变更清单与测试报告。
```
