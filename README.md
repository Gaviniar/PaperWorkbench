# Paper Workbench

面向单机科研写作的 **双语 LaTeX 论文写作桌面工作台**（Electron + React + FastAPI），将 PDF 双向定位、内容寻址增量翻译、Staging 隔离改稿 Diff 与多模型 Agent 协作整合在统一窗口中。

## 核心特性

1. **三栏协同科研写作界面**
   - **左侧 PDF 预览栏**：按页懒渲染、适应栏宽、深色护眼滤镜、SyncTeX 正反向精准定位；支持划词定位与按住 `Alt` 框选图表并自动裁切缩略图加入批注。
   - **中间译文 / 源码 / Diff 视图**：
     - **连续译文阅读流**：按段落骨架哈希做内容寻址缓存，修改局部公式或文字仅补译变动段落；悬停 `[cite_key]` 弹出 `.bib` 文献详情卡；支持「纯中文 / 点击展开原句 / 上英下中」切换与双向同步滚动锁。
     - **本地 Monaco 源码编辑器**：内置离线 Monaco 编辑器与乐观锁基线校验，防止外部修改静默覆盖。
     - **Staging Diff 审阅视图**：支持行内（Inline）与并排（Split）对比、手动微调后先在 Staging 验证编译、按文件或整轮原子写回及一键撤回（Undo Last Turn）。
   - **右侧 Agent 协作与批注队列**：支持本机 `codex app-server`、`agy acp` 与 OpenAI-Compatible API；具备原生温会话复用、运行中实时引导（`Alt+Enter` Steer）与待发队列（`Enter` Queue）、思考过程实时计时器、按 `call_id` 精确配对的结构化工具活动流、消息编辑并重发/一键重试、`Ctrl+V` 多模态贴图附件、中止/超时保留局部 Diff 及基于 `pending_review` 的连续叠加改稿；内置 `/check` 静态+语义核查、`/fix` 编译与排版修复、`/concise` 精简压行、`@` 文件/章节/文献引用以及 Batch Marks 批量批注队列。
2. **双模运行与桌面体验**
   - **开箱即用桌面客户端**：内置冻结后端服务与离线前端资源，无需手动配置 Python 或 Node.js 运行环境；支持系统通知弹窗、完成提示音与多工作区管理。
   - **外部 IDE / MCP 双屏联动**：暴露本地 MCP Server（`paper_get_selection`、`paper_read_context`、`paper_list_marks`、`paper_propose_edit`、`paper_get_build_diagnostics`），支持一键折叠右侧对话进入宽屏双栏审阅模式。
3. **GitHub Release 自动更新**
   - 启动时自动检查 `Gaviniar/PaperWorkbench` 最新 Release 并展示更新日志询问是否升级；
   - 安装版支持从 GitHub 官方域名一键下载新版安装程序并强制校验 `SHA256SUMS.txt` 后拉起安装；源码运行版支持在干净工作区安全快进同步并自动构建；支持「跳过此版本」与在「设置 → 通用」中随时手动检查。

## 下载与安装（Windows 推荐）

普通用户无需安装 Python、uv、Node.js 或 Git：

1. 前往本仓库 [GitHub Releases](https://github.com/Gaviniar/PaperWorkbench/releases) 页面，下载最新版本的 **`PaperWorkbench-Setup-0.0.6.exe`**（可选同时下载 `SHA256SUMS.txt` 核验文件完整性）。
2. 双击运行安装向导，选择安装目录并创建桌面快捷方式，完成后直接启动 **Paper Workbench** 即可使用内置演示论文体验完整功能。

### 前置依赖：本地 LaTeX 编译环境

Paper Workbench 依赖本机已安装的 LaTeX 发行版完成 PDF 编译与 SyncTeX 定位：

- **Windows**：推荐安装 [TeX Live](https://www.tug.org/texlive/) 或 [MiKTeX](https://miktex.org/)，并确保 `latexmk`、`pdflatex`（或 `xelatex`）与 `synctex` 位于系统 `PATH` 中（也可在应用内「设置 → LaTeX 工具链」指定路径）。
- **可选能力**：
  - 如需使用同步译文，可在「设置 → 同步翻译与隐私」中配置 DeepL API Free、DeepL API Pro、DeepSeek、自定义 OpenAI-Compatible API Key 或本地 Ollama；
  - 如需使用内嵌 Agent 改稿，可在「设置 → Providers」中配置本机 `codex` / `agy` CLI 或自定义 API。

## 阅读和翻译

- 将指针放在 PDF 阅读区，按住 Ctrl 滚动鼠标滚轮即可缩放。普通滚轮用于翻页。缩放范围为 55% 至 240%，松开后自动高清重绘。
- 在「设置 → 同步翻译与隐私」选择与账户匹配的 DeepL API Free 或 Pro，填写 [DeepL API 密钥](https://developers.deepl.com/docs/getting-started/auth) 或设置环境变量 DEEPL_AUTH_KEY。先保存，再测试连接。测试会发送一句示例。切换服务或地址时请重新确认密钥。
- 在通用设置选择中文、英文或日文。DeepL 自动识别源语言，通过 [XML 标记](https://developers.deepl.com/docs/translate/translating-xml) 保护公式、引用与手动术语。每批最多合并 50 段，超长单段需拆分。仅支持官方 [v2 文本翻译接口](https://developers.deepl.com/api-reference/translate/request-translation)。
- 自动发现的词条作为候选，不会让已显示的译文消失。手动修改术语后，受影响的段落会保留上次成功译文，点击提示可更新。旧版本未锁定且无备注的术语按候选处理。切换模型或目标语言时使用独立缓存。
- 首次打开工程（包括可写演示副本）请先检查内容，再决定是否信任并编译。自动翻译可以单独关闭。源码编辑要求有效的 UTF-8，支持 BOM。遇到其他编码请先备份，再用外部编辑器转换。
- 本版本 Windows 安装程序未签名。请从本仓库的 Release 下载，用 PowerShell 的 Get-FileHash 核对 SHA-256。摘要可以验证文件一致性，无法独立确认发布者身份。升级前请先保存正在编辑的文件。

## Agent 对话和授权

向上滚动可以暂停跟随输出。滚回底部或点击「回到最新」即可恢复。重新打开对话时，工作台优先恢复这个工程、这条对话上次选择的服务、模型和推理强度。

点击 Agent 顶部的权限菜单可切换策略，变更从下一轮生效。

- **智能审批**是新对话的默认设置。当前工作副本内自动放行，联网、外部命令、跨目录读写及写入 `.paper-workbench/reference_papers` 会弹窗询问，并持续保护原稿 `.tex`/`.bib` 避免绕过 Diff 直接覆盖。前后台均可收到提醒，可在通知设置中单独关闭。
- **严格沙盒**直接拦截需要额外授权的操作。
- **Full access** 仅在桌面端提供，与 Codex / T3 Code 的原生 Full access 语义对齐。确认风险后，当前工程的这条对话将解除命令、联网与目录审批限制（Codex 启用 `danger-full-access` 与 `never`，重启后继续有效，切回其他模式可撤销）。改稿默认仍在 Staging 副本中发起以保留 Diff 审阅，下载的参考文献可持久存放在 `.paper-workbench/reference_papers`；若 Agent 直接写入原稿目录，工作台会自动同步刷新并给出明确提示。提问与 `/check` 仍禁止改写原稿，同时放行外部只读与联网检索。详见 [安全说明](SECURITY.md)。
- **拦截恢复与真实状态反馈**：在智能审批或严格沙盒下，若因原稿保护或过期副本拦截导致本轮中断（即使拦截前已输出进度说明，或连带取消了同批并行工具调用），工作台最多自动在同会话中追加一次引导以继续完成未拦截步骤；若仍未恢复，将明确标记为失败中断而非误报完成。手动拒绝、审批超时或主动停止时不会自动追加。

## 开发者源码运行与打包

如需从源码开发、运行测试或自行构建 Windows 安装包，请确保已安装 **Python 3.10+（推荐 `uv`）** 与 **Node.js 22.18.0**（本次验证版本），完整回归另需 Chrome 和含 latexmk、BibTeX、SyncTeX 的 TeX Live：

```powershell
# 1. 安装后端依赖
cd backend
uv sync --frozen --extra dev --extra build

# 2. 安装前端与桌面端依赖并构建前端
cd ..\frontend
npm ci
npm run build
cd ..\desktop
npm ci
node node_modules/electron/install.js

# 3. 启动桌面客户端（开发热更新可追加 -Dev）
cd ..
.\start-desktop.ps1

# 4. 运行完整自动化回归矩阵（后端测试 + Vitest + 类型检查 + Chrome Playwright E2E）
.\backend\.venv\Scripts\python.exe .\scripts\regression.py

# 5. 一键打包 Windows 独立安装程序（输出至 release/PaperWorkbench-Setup-<version>.exe）
.\backend\.venv\Scripts\python.exe .\scripts\build_windows_installer.py
```

## 连接外部 IDE

桌面客户端启动本机 HTTP 后端并将实时端口写入 `~/.paper-workbench/runtime.json`，MCP 桥接进程会自动发现当前活跃后端地址（亦可显式通过 `PAPER_WORKBENCH_URL` 覆盖）：

- **安装版用户（零依赖推荐）**：在应用内「设置 → 通用 → 外部 MCP 接入」中一键复制配置 JSON，直接调用打包内置的 `paper-workbench-backend.exe --mcp`，无需额外安装 Python 或 `uv`。
- **源码运行版**：同一设置卡片会自动生成附带 `cwd` 与 `env.PYTHONPATH` 的 `.venv` Python `-m app.mcp_server` 配置，适配 T3 Code 等任意 MCP 客户端。开发模式可用 `.\start-desktop.ps1 -Dev -Port 8766` 同时配置后端与 Vite。

参见 [隐私与安全说明](SECURITY.md)、[第三方组件](THIRD_PARTY.md) 和 [回归矩阵](REGRESSION.md)。
