# Rivulet

Rivulet 为 Windows 提供桌面助手和视觉操作工具。独立运行时可以使用自己的对话窗口。启用 DeepSeek Harness 插件时，Rivulet 只显示悬浮球并提供桌面工具，模型、对话记录和任务规划由 DSH 管理。

## 安装 Windows 版

1. 打开 [Rivulet 1.5.4 发布页](https://github.com/ruohuawang/rivulet/releases/tag/v1.5.4)，下载 [Windows x64 压缩包](https://github.com/ruohuawang/rivulet/releases/download/v1.5.3/Rivulet-1.5.4-Windows-x64.zip)。
2. 完整解压到固定目录，例如 `C:\Apps\rivulet-1.5.4`。保留 `Rivulet` 文件夹中的 `_internal`。
3. 双击 `Rivulet\Rivulet.exe` 启动独立版。首次使用时，在设置中填写模型地址、模型 ID 和 API Key。
4. 如需桌面快捷方式，在解压目录的 PowerShell 中运行：

   ```powershell
   .\Rivulet\Rivulet.exe desktop --install-shortcut
   ```

发布页提供 SHA-256 校验文件。升级时将新版解压到带版本号的目录，快捷方式会在下次启动时从已登记位置选择版本最高的可用程序。

## 在 DSH 安装 Rivulet CUA

需要 Windows、DeepSeek Harness 0.4.0-rc.1 和可接收图片的 DSH 模型。先按上面的步骤解压 Rivulet。

1. 将 `RIVULET_EXE` 设置为实际的 EXE 路径。以下 PowerShell 命令将它保存为当前用户环境变量。请替换示例路径。

   ```powershell
   [Environment]::SetEnvironmentVariable("RIVULET_EXE", "C:\Apps\rivulet-1.5.4\Rivulet\Rivulet.exe", "User")
   $env:RIVULET_EXE = "C:\Apps\rivulet-1.5.4\Rivulet\Rivulet.exe"
   ```

2. 在 DSH 的「添加插件」中粘贴下面的 GitHub 地址，点击安装并启用。

   ```text
   https://github.com/ruohuawang/rivulet/releases/download/v1.5.4/rivulet-cua-1.5.4.tgz
   ```

   也可以在新开的终端中运行：

   ```powershell
   dsh plugin --profile web add https://github.com/ruohuawang/rivulet/releases/download/v1.5.4/rivulet-cua-1.5.4.tgz
   dsh web
   ```

3. 重启已运行的 DSH，使其读取新的环境变量。在 DSH 对话中输入 `/cua 打开浏览器，进入 Hugging Face`。任务的观察、工具调用和回复都显示在该 DSH 对话中。
4. 点击桌面悬浮球可以向 DSH 发送文字。面板中选择目标对话。只有一个已打开的主对话时会自动选中；多个对话时请核对所选对话。

插件启用后只启动悬浮球。独立版对话窗口由你手动启动。DSH 需要保持运行。独立版与 DSH 插件均为 1.5.4。插件通过 GitHub 附件分发，目前需要粘贴链接或选择下载的 `.tgz` 文件。

### 可靠执行与连续观察

DSH 插件与本地执行器之间保持一个持久 worker（JSONL stdio、协议握手、request_id 关联与心跳），不再每次动作启动新进程；保留 `--dsh-tool` 兼容路径。每次截图返回 observation token，包含采集时间、窗口身份、显示器布局与目标区域状态；动作前由本地驱动核验，过期会返回 `STALE_OBSERVATION` 并附新截图。

每个动作携带 action_id 与 `NOT_EXECUTED` / `DISPATCHED` / `VERIFIED` / `UNKNOWN` / `FAILED` 状态。结果验证依据动作后置条件，不把返回截图当作成功；`UNKNOWN` 时先重新观察，不自动重放可能已执行的动作。桌面租约跨会话生效，同一时间默认只有一个前台任务；检测到用户物理输入或紧急停止键时暂停，退出与取消会释放按键和鼠标状态。

可选 5–15 FPS 环形缓冲提供变化检测、按需局部截图与 Windows UI Automation 语义目标（坐标为回退），并提供 `observe`、`wait_for_change`、`verify` 与可恢复的任务状态。Rivulet Teach 支持显式原生录制与 FFmpeg 视频导入，将观察事件与推断事件分离，生成带语义目标和证据的参数化技能；技能需校验并在实时环境中试运行后才可注册，失败会生成新版本而不覆盖已验证版本。

### 1.5.3 共享 CUA Core 与双入口一致性

原生客户端与 DSH 插件现在共用 `rivulet/integrations/hybrid/` 中的 `SharedCuaService`：路由、观测、动作派发、权限、租约、UNKNOWN 恢复、Teach 与技能运行只实现一次，两个宿主仅负责模型循环、界面和平台注入。每次回执携带 `route`、`reason`、`reason_code`、`mode`、`capability`、`lifecycle` 与脱敏 `metrics`（单次真实观测总耗时、图像字节、回执状态，不含敏感文本或原始截图）。

`observe` 默认 `semantic`（不编码 JPEG）；`screenshot`、`include_image` 与视觉定位请求显式获取 `region`/`full`。`wait_for_change` 显式采集同范围视觉基线，绝不对 `None` 计算差异。结构化唯一目标优先，歧义时局部视觉，局部不足时全图，缺少能力返回明确的 `unsupported` 与 reason code。模型自报置信度不作为校准概率，也不决定路由。

`UNKNOWN` 恢复严格区分未派发、已派发未知与已验证：只接受可信内部后置条件验证器（例如真实可访问文件状态、应用状态、窗口关闭），无法证实则保留 `UNKNOWN` 并提示用户，绝不自动重放。浏览器 DOM 仅连接用户明确授权的单一实例、标签页与 origin；不自动开启全局调试端口，不跨 origin 复用授权；导航或切换标签页会使旧 token 失效。

原生「能力设置 → 电脑控制」提供窗口选择/授权、后台/前台模式、暂停/停止/恢复和当前能力路由展示；「示范学习」面板与 DSH 的 `rivulet_teach` 共用同一后端与技能库。详细工具映射、调用链与未完成项见 `CHANGELOG.md` 的 1.5.3 条目。

### 1.5.4 原生默认入口、浏览器集成、Teach 视频理解与生命周期静态整改

- T1 原生默认入口：新增单一组合根 `rivulet/desktop/native_composition.py`，一次创建共享窗口提供器（常驻 helper）、`HostAuthorization` + `DesktopLease`、授权 UI 回调、共享 `SharedCuaService`、`BrowserSessionManager`、`TeachService`（已接入用户配置的图像模型）与共享技能库，并注入 `DesktopController`（`set_cua_adapter` / `submit`）和 `ChatService`。普通桌面任务默认走共享 Core（`cua_windows` → `cua_window_select` → `cua_observe` → `cua_action` → `cua_verify`），每个任务绑定独立 `HostScope` 并拥有独立取消信号；停止、关闭与任务切换会取消该任务作用域并只释放该任务拥有的授权、窗口、浏览器会话与观测。旧 `StreamRuntime` 仅在显式 `stream_compat=True`（或环境变量 `RIVULET_DESKTOP_STREAM_COMPAT=1`）时启用，未知状态不会自动回退或重放。
- T2 浏览器产品集成：新增 `browser_session.py`（`BrowserSessionManager`、受控 Playwright 会话传输、显式 CDP 端点连接，拒绝通配/公网调试端口，不扫描端口）；`BrowserAdapter` 统一 `open/observe/find/dispatch/verify/release`，绑定实例/标签页/origin，导航使旧 token 失效，跨 origin 必须重新授权，派发后自动失效并重新观察；`SharedCuaService.browser_*` 与桌面动作共用同一回执、UNKNOWN 恢复与 lease 暂停状态机。原生 `cua_browser`、对话浏览器工具（`chat_browser.py`，仅使用用户配置的允许网站，无需 CDP 参数）与 DSH `rivulet_cua_browser` 共用该接口；无授权连接时返回明确中文指引。
- T3 Teach 视频理解：`TeachService.interpret` / `interpret_trajectory` 按时间顺序分批（每批 1–3 帧）附带任务目标调用注入的解释器；原生 `ModelProviderInterpreter` 复用用户配置的图像模型（经 `EgressGuard`），DSH 侧使用宿主 Agent 并在 `allow_model_transfer=true` 时才传输帧。所有推断步骤强制 `needs_review=true`，只保留语义目标候选、参数候选、前后置条件、时间范围与证据帧，绝不编造 UIA AutomationId、窗口句柄、输入文本或桌面坐标；结果写入可编辑草稿（`needs_review`），模型缺失/失败/歧义时返回 `MANUAL_ANNOTATION_REQUIRED` 并保留人工标注路径。原生「示范学习」面板的草稿、保存与版本管理改用共享版本化技能库（`SkillRegistry`），新增「AI 理解视频」按钮（每次传输单独确认）。
- T4 生命周期静态整改：`HostAuthorization.bind_page` 拒绝时不再覆盖授权文件；`SharedCuaService` 以任务作用域隔离授权、token、取消与原生观测，取消单个任务不再禁用其他任务；`action` 仅在 `UNKNOWN` 时保持 `DISPATCHED_UNKNOWN`，未派发/失败回执正确关闭；`RecoveryController` 重启后恢复持久化未决回执；`SkillExecutor` 每步刷新观测 token、未派发重试重新解析目标并返回 `next_step_index`；常驻 helper 停止后回收进程并丢弃未读取的 stderr 管道；浏览器/窗口释放区分自有（关闭）与借用（仅解除绑定）。
- 配置方式：原生默认路径无需额外配置；显式兼容旧视觉后端可设 `stream_compat=True` 或 `RIVULET_DESKTOP_STREAM_COMPAT=1`；浏览器工具在「对话工具」中启用并填写允许的网站（`desktop/chat_browser.json`）；受控浏览器由系统已安装的 Playwright 启动，或由用户显式提供本地已授权 CDP 端点；Teach 视频理解使用「设置」中当前激活的图像模型；共享状态目录为 `%LOCALAPPDATA%\Rivulet\cua_core`（可用 `RIVULET_CUA_STATE_DIR` 覆盖）。
- 桌面快捷方式：每次发布将独立版构建到 `C://agents//rivulet-<版本号>//Rivulet//Rivulet.exe`，桌面 `Rivulet.lnk` 指向版本选择启动器 `%LOCALAPPDATA%\Rivulet\launcher\launch_latest.ps1`，启动时自动选择 `C://agents//rivulet-*` 中 `--version` 最高的可用版本。新版本构建完成后无需重建快捷方式即可生效；若需修复快捷方式，运行 `Rivulet.exe desktop --install-shortcut`。

> 注意：1.5.4 为源码交付，仅完成静态源码与文档核对，未运行测试、模型 preflight、实机回归、浏览器实机操作或科学实验，不宣称性能提升或泛化率。等待用户另行指示后再开展验证。

## 独立版使用

在 Rivulet 对话窗口中输入问题，或输入 `/cua` 加上电脑操作目标。独立版使用自己的模型设置和任务记录。视觉代理根据最新截图决定下一步，确认完成后结束。可在[键盘设置说明](docs/CUA_KEYBOARD.md)中查看禁止列表和紧急停止键。涉及敏感操作时，请检查授权提示。锁屏或 Windows 权限提示可能影响桌面操作。

## 安装 Canvas

打开长期任务工作台，选择「从链接安装」，使用默认的官方 GitHub 发布链接。也可以从发布页下载 `rivulet_canvas-3.4.0-py3-none-any.whl`，通过「安装 / 更新画布」选择本地文件。详见 [Canvas 安装说明](docs/CANVAS_INSTALL.md)。

## 从源码运行

在仓库根目录的 PowerShell 中运行：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[desktop,vision]"
.\.venv\Scripts\python.exe -m rivulet init
.\.venv\Scripts\python.exe -m rivulet doctor
.\.venv\Scripts\python.exe -m rivulet desktop
```

## 桌面版的能力

在独立版对话窗口左侧点击「能力」，或从右上角省略号菜单进入。可以管理记忆和知识记录、查看已发现的技能、为当前项目关联本地目录并查看 AGENTS.md。记录需要勾选允许在相关对话中使用，才会参与检索。DSH 插件由 DSH 管理对话，独立版的本地记录不会自动同步到 DSH。

### 本地调试记录

独立版会把模型请求、服务返回的内容与推理字段、工具调用和结果写入本地工作区的 `history/raw`。默认工作区为 `~/rivulet-workspace`，也可通过 `RIVULET_WORKSPACE` 指定。可从「能力」中打开记录查看。桌面请求各有一个 JSONL 文件，后台 CUA 任务另存为 `cua-<任务 ID>-<标识>.jsonl`，桌面记录中的任务 ID 可用于查找对应文件。模型服务没有返回的内部推理无法记录。DSH 对话由 DSH 保存，插件调用的本地工具记录以实际产生的记录为准。

从 1.1.0 起，工作区的 `history/timing` 目录里有同名的耗时记录。按 `step` 查看步骤，按 `phase` 查看截图、审批、请求、首个输出和动作执行。 `since_start_ms` 是从记录开始到该事件的毫秒数，`duration_ms` 是当前阶段的耗时。阶段之间可能包含彼此，例如动作耗时包含审批和截图校验。可用 `http_request_id` 对照同一次请求的发送与响应记录。

原始记录可能包含对话内容、截图、文件内容及工具参数。文件保存在本机且未加密，请妥善保管，分享前检查并移除敏感信息。程序不记录 HTTP 认证头。

## 记忆、知识和技能

记忆和知识保存在工作区的 SQLite 文件中。只有显式启用上下文检索的记录才会在匹配任务时发送给模型。数据库未加密，请勿保存密钥。

项目技能可放在 `.rivulet/skills/<名称>/SKILL.md`。任务中写 `$名称` 可明确选用技能。

- [记忆与知识库](docs/knowledge-store.md)
- [本地技能](docs/LOCAL_SKILLS.md)
- [与 DeepSeek Harness 的功能对照](docs/HARNESS_FEATURES.md)
- [DSH 插件说明](plugins/rivulet-cua/README.md)
- [版本记录](CHANGELOG.md)

Rivulet 的原型来自 wangruohua 开发的 gpa（General Purpose Agent）。项目也参考了 Opensky 的桌面常驻形式和 MiniSkydive 的流式电脑操作设计。
