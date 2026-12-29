# Paper Workbench

面向单机科研写作的 **双语 LaTeX 论文写作桌面工作台**（Electron + React + FastAPI），将 PDF 双向定位、内容寻址增量翻译、Staging 隔离改稿 Diff 与多模型 Agent 协作整合在统一窗口中。

## 核心特性

1. **三栏协同科研写作界面**
   - **左侧 PDF 预览栏**：按页懒渲染、适应栏宽、深色护眼滤镜、SyncTeX 正反向精准定位；支持划词定位与按住 `Alt` 框选图表并自动裁切缩略图加入批注。
   - **中间译文 / 源码 / Diff 视图**：
     - **连续译文阅读流**：按段落骨架哈希做内容寻址缓存，修改局部公式或文字仅补译变动段落；悬停 `[cite_key]` 弹出 `.bib` 文献详情卡；支持「纯中文 / 点击展开原句 / 上英下中」切换与双向同步滚动锁。
     - **本地 Monaco 源码编辑器**：内置离线 Monaco 编辑器与乐观锁基线校验，防止外部修改静默覆盖。
     - **Staging Diff 审阅视图**：支持行内（Inline）与并排（Split）对比、手动微调后先在 Staging 验证编译、按文件或整轮原子写回及一键撤回（Undo Last Turn）。
   - **右侧 Agent 协作与批注队列**：支持本机 `codex app-server`、`agy acp` 与 OpenAI-Compatible API；支持 `/check` 静态+语义核查、`/fix` 编译与排版修复、`/concise` 精简压行、`@` 文件/章节/文献引用以及 Batch Marks 批量批注队列。
2. **双模运行与桌面体验**
   - **开箱即用桌面客户端**：内置冻结后端服务与离线前端资源，无需手动配置 Python 或 Node.js 运行环境；支持系统通知弹窗、完成提示音与多工作区管理。
   - **外部 IDE / MCP 双屏联动**：暴露本地 MCP Server（`paper_get_selection`、`paper_read_context`、`paper_list_marks`、`paper_propose_edit`、`paper_get_build_diagnostics`），支持一键折叠右侧对话进入宽屏双栏审阅模式。
3. **GitHub Release 自动更新**
   - 启动时自动检查 `Gaviniar/PaperWorkbench` 最新 Release 并展示更新日志询问是否升级；
   - 安装版支持从 GitHub 官方域名一键下载新版安装程序并强制校验 `SHA256SUMS.txt` 后拉起安装；源码运行版支持在干净工作区安全快进同步并自动构建；支持「跳过此版本」与在「设置 → 通用」中随时手动检查。

## 下载与安装（Windows 推荐）

普通用户无需安装 Python、uv、Node.js 或 Git：

1. 前往本仓库 [GitHub Releases](https://github.com/Gaviniar/PaperWorkbench/releases) 页面，下载最新版本的 **`PaperWorkbench-Setup-0.0.1.exe`**（可选同时下载 `SHA256SUMS.txt` 核验文件完整性）。
2. 双击运行安装向导，选择安装目录并创建桌面快捷方式，完成后直接启动 **Paper Workbench** 即可使用内置演示论文体验完整功能。

### 前置依赖：本地 LaTeX 编译环境

Paper Workbench 依赖本机已安装的 LaTeX 发行版完成 PDF 编译与 SyncTeX 定位：

- **Windows**：推荐安装 [TeX Live](https://www.tug.org/texlive/) 或 [MiKTeX](https://miktex.org/)，并确保 `latexmk`、`pdflatex`（或 `xelatex`）与 `synctex` 位于系统 `PATH` 中（也可在应用内「设置 → LaTeX 工具链」指定路径）。
- **可选能力**：
  - 如需使用同步译文，可在「设置 → 同步翻译与隐私」中配置 DeepSeek / 自定义 OpenAI-Compatible API Key 或本地 Ollama；
  - 如需使用内嵌 Agent 改稿，可在「设置 → Providers」中配置本机 `codex` / `agy` CLI 或自定义 API。

## 开发者源码运行与打包

如需从源码开发、运行测试或自行构建 Windows 安装包，请确保已安装 **Python 3.10+（推荐 `uv`）** 与 **Node.js 20+**：

```powershell
# 1. 安装后端依赖
cd backend
uv sync --extra dev

# 2. 安装前端与桌面端依赖并构建前端
cd ..\frontend
npm install
npm run build
cd ..\desktop
npm install

# 3. 启动桌面客户端（开发热更新可追加 -Dev）
cd ..
.\start-desktop.ps1

# 4. 运行完整自动化回归矩阵（后端测试 + Vitest + 类型检查 + Chrome Playwright E2E）
.\backend\.venv\Scripts\python.exe .\scripts\regression.py

# 5. 一键打包 Windows 独立安装程序（输出至 release/PaperWorkbench-Setup-<version>.exe）
.\backend\.venv\Scripts\python.exe .\scripts\build_windows_installer.py
```
