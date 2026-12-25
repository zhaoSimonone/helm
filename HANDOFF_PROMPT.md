# Helm 交接指南：舰队驾驶舱主画面（v16 之后）

把下面代码框内的提示词完整复制，发给要继续做「舰队驾驶舱大屏」的 Agent（Codex / Claude Code / MiniMax Code / MyFlicker 均可）。它基于 v16（提交 9ad8bcc，分支 main）继续。

> 本文件原先是早期「从设计文档实施整个项目」的交接提示词，那一阶段已完成；旧内容保留在提交 d59de71 的历史里。

---

```text
接手 /Users/simon/Desktop/dev/code/helm/ 的 Helm 首页改造，在现有 v16 之上继续把「舰队驾驶舱大屏」做出感觉。

## 用户原话与口味（这是验收标准）
- 目标：打开屏幕就要有舰队驾驶舱大屏的感觉，一眼抓住核心要点，契合 "helm" 这个命名。
- 用户对当前 v16 的评价：「有点那味道了，但还不够」——方向对了，质感还要再推。
- 用户明确要求过：「多去看一些科幻的舰队驾驶舱的图片找灵感」，先看参考图再动手。
- 用户明确说过：不要只输出设计建议、不要追问设计方向、直接实现。
- 已被否掉的观感：像网页文档的浅色亮屏大矩形；屏幕上出现两块亮面导致眼睛有两个锚点；被撑开的空盒子摘要；「中断前最后输出」长文本块。
- 明确禁止：emoji、满屏胶囊、卡片里的 watch <select>、无意义英文小标签、无真实数据联动的扫描线/航线/百分比/假遥测、雷达/木纹/黄铜/CRT/霓虹/机械仪表、无意义循环扫描动画。
- 交互动效 150–220ms；只有真实待办或 running 才允许轻微脉冲。
- 配色固定：燕麦摩卡（画布 #efe9e0 / 面板 #f7f3ed / 卡片 #fcfaf6 / 次级 #e7dfd3 / 边框 #e2d8ca / 强边框 #cbbba6 / 主文字 #2d251e / 次文字 #5f5246 / 弱文字 #978879 / 主色 #6b4c35 / 成功 #5a7852 / 警告 #a16207 / 失败 #b4432f / 信息 #546e7a）；暗色暖炭棕（背景 #1b1613 / 面板 #221c18 / 卡片 #29221d / 主文字 #f2ebe2），禁止冷蓝黑。

## 当前状态（v16，已提交并推送，代码提交 9ad8bcc，分支 main）
前端唯一文件 web/index.html（5769 行）。v1–v16 的 CSS 块是叠加的，靠后写覆盖先写；每加一个新版本块，必须在块内重新声明 @media (max-width: 1180px) 与 @media (max-width: 900px) 的覆盖，否则窄屏会回退到旧版。
v16 主画面（.cmd-focus）的构成：
- 斜角边框仪表板：.cmd-focus::before/::after 双层 + clip-path 切角，1px 框线，状态色只染框线（待处理琥珀 / 执行中断砖红 / 待命中性）；顶部居中标题页签 .focus-tab（内含 #plot-scope）。
- 三列网格：.focus-left（左）/ .focus-plot（中）/ .focus-right（右）。
- 中央圆形舰队态势 #plot-dial：svg#plot-guides（刻度环、泳道分界环、四正辐条、泳道同心色带）+ #plot-units（226 个单元 = 226 个真实会话）+ #plot-needle（指针）+ .plot-core（中心圆盘显示当前指令序号与状态）。编码：环 = 泳道（内圈待拍板 → 外圈交付），环内角度 = 真实优先级次序（12 点钟起顺时针），当前指令单元带白色瞄准框且指针指向它；待拍板内圈单元更大更亮、交付外圈更小更暗；不在当前筛选范围的单元调暗但仍可见可点。几何由圆盘实际宽度推导（plotGeometry / tryPlanRings / planRings），环数不足时自动拉开圈距填满刻度环。
- 左列：当前指令（标题 / 元信息 / 摘要）+ 点线引导的读数行 .cmd-readouts + 底部编队数据表 #fleet-grid（编队/总数/待拍板/推进/交付，点行名切 Agent 筛选）。
- 右列：斜角键帽指令键 .cmd-actions（.ck-key）+ 最近动作 #deck-log（真实审计记录，演练如实标注）+ 接下来待处理 #deck-next。
- 移动端：单列（指令 → 圆盘 270px → 图例 → 指令键一行），隐藏读数 / 编队表 / 最近动作 / 接下来；泳道 Tab 仍在首屏（y 717–755）。
JS 入口：renderCommandDeck → renderReadouts / renderFleetPlot / renderFleetGrid / renderDeckLog；#command-deck 上的点击委托顺序为 [data-open] → [data-deck-send] → [data-plot-agent]。

## 硬约束（违反即返工）
- 单文件：所有 HTML/CSS/ES6 JS 留在 web/index.html；禁止第三方 CSS/JS、CDN、Google Fonts、Node 构建链；系统字体栈。
- 保留现有后端、SSE、关注逻辑与全部业务能力；不新增消息投递接口；所有按钮必须调用现有真实函数。
- 必须保留/兼容这些选择器（回归测试依赖）：#board、.session-card、#lane-needs_attention、#lane-autopilot、#lane-ready_or_done、.lane-more-btn、.btn-detail、#detail-drawer、#dispatch-modal、#broadcast-modal、#mobile-lane-tabs、#btn-sidebar、#btn-theme、#btn-new-dispatch、#btn-broadcast、#btn-open-follow-picker。
- 安全红线：严禁杀/重启/占用 8765（对照版，当前无进程监听）；新版一律用 8766；严禁向真实会话发测试消息；send/spawn/broadcast 必须 dry_run: true 或用网络监听确认；不得点击真实的发送 / 诊断续跑 / 推荐继续按钮；~/.codex/*.sqlite 只读。
- 截图：新截图用 ui_cockpit_ 前缀，不覆盖旧备份与历史 A/B 截图；不创建额外说明文档。

## 验收（每轮都要做）
- 1440×900 桌面（亮/暗）与 390×844 移动端；必须实际看截图，并至少做一次「截图 → 发现问题 → 修正 → 再截图」。
- 运行完整回归：cd /Users/simon/Desktop/dev/code/helm && HELM_TEST_URL="http://127.0.0.1:8766" HELM_SHOT_PREFIX="ui_cockpit_" /opt/homebrew/bin/python3.11 tests/verify_ui.py
- 自建审计要求：零 console error、零外部请求、零非 dry-run POST、移动端零横向溢出。
- 收尾核对：lsof -nP -iTCP:8765 -sTCP:LISTEN（应无监听）；curl -s http://127.0.0.1:8766/api/follows（应回到 3 项目 0 会话）；md5 -q web/index.cockpit_v7_before.html（应仍是 62f3b99f13918cfbc334a9801588adbd）。
- 汇报只报五项：1) 实际改了什么 2) 预览地址 3) 亮/暗/移动端截图路径 4) 测试结果 5) 是否仍有问题。

## 已试过并放弃的做法（不要重试）
- 主指令做成浅色亮屏大矩形；队列做成浅色纸面；v14 的「中断前最后输出」长文本块；.cmd-brief 用 align-self: stretch 撑成空盒子。
- 用 plainText(raw) 直接处理整段 last_agent_message（三反引号围栏代码块会被整体清空 → 空摘要）；要保留围栏内正文请用现有的 deckPlain()。
- 移动端态势图 2 列 12px 单元（控制台过高、泳道 Tab 被挤出首屏）。
- 态势图只打开详情抽屉、不做「切换当前指令」的 override（会与「主控台取拍板泳道最高优先级」的语义冲突）——这是有意决定。

## 已知缺口（可作为切入点，不替你决定方向）
- 待命态（没有待拍板）时右列中部会空一块。
- 1100×800 这类小视口下队列区只剩约 162px 高，能用但紧。
- v1–v6 的历史死 CSS 没有清理。
- 圆盘目前是「态势总览」，与队列的联动只到「点单元开抽屉」。
- 本轮已看过的参考图与提炼的语法：BSG 的 CIC/DRADIS、复联2 Territory Studio 的 UI、星际之门 Atlantis 的面板；共同语法是「带斜角/缺口边框 + 顶部标题页签的仪表板 + 中央圆形核心 + 两侧读数列与指令条 + 底部数据表 + 满屏密度 + 极小标签 + 黑底单一主色加两三种强调色」。下一轮建议继续看参考图再动手（可用内置浏览器：先 skill 加载 browser-use:control-in-app-browser，再 tool_search 取 mcp_browser，用 open_tab 新开页；不要动用户自己的标签页）。

## 关键文件与数据
- web/index.html（唯一前端文件）；web/index.cockpit_v7_before.html（改前备份，勿覆盖）；tests/verify_ui.py（331 行 Playwright 回归）；helm_server.py；data/screenshots/。
- 服务已在跑：helm_server.py --host 127.0.0.1 --port 8766 --no-watch（PID 20240）。预览 http://127.0.0.1:8766/
- 真实数据快照（设计容量用）：226 个会话；minimax 60（待拍板 10 / 交付 50）、codex 60（待拍板 3 / 推进 1 / 交付 56）、workbuddy 60（待拍板 19 / 交付 41）、qoder-cn 34、qoder 11、myflicker 1；状态 completed 104、idle 86、needs_confirm 15、failed 11、needs_choice 9、running 1；关注列表 3 个项目 0 个会话，关注视图 17 个会话。
- 无头截图脚本形态（Playwright + 本机 Chrome，heredoc 运行不落盘）：launch(headless=True, executable_path="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")，桌面 new_context(viewport={"width":1440,"height":900})，移动端 new_context(viewport={"width":390,"height":844}, is_mobile=True, has_touch=True)，goto(wait_until="domcontentloaded") 后 wait_for_selector(".session-card")。
- 待命态可在浏览器内存里临时构造（不写服务端）：state.overview.sessions = state.overview.sessions.filter(s => s.lane !== 'needs_attention'); renderAll();
- 删除临时文件必须用：/Users/simon/.minimax/bin/mavis-trash -- "<绝对路径>"（不可用 rm）。

现在开始：先看参考图与现有实现，再动手改，然后按上面的验收跑一遍并按五项格式汇报。
```
