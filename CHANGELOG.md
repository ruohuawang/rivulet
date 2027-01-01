# 更新记录

## 1.5.7

- 桌面任务默认向模型返回窗口截图，使用截图像素坐标点击并在动作后返回新图像。显式语义观察保留为辅助诊断。
- UIA 继续用于敏感区域遮挡、窗口与焦点校验，视觉观察不向模型发送控件候选。桌面任务不通过浏览器接口执行。
- 路由采用实际观察到的 UIA 可用性与完整性，键盘输入核对前后两次观察的焦点。

## 1.5.4

### 桌面对话修复

- 修正原生 CUA 对话作用域引用，使用 `ChatRun.conversation_id`，避免发送消息时出现 `AttributeError: 'ChatRun' object has no attribute 'cid'`。
- 增加原生 CUA 作用域绑定和失败清理的回归测试。版本号保持 1.5.4。

> 源码交付：仅完成静态源码、调用链阅读与文档核对；未运行测试、回归、实机运行、模型 preflight、性能测量、实验、验收矩阵或技能试运行，不宣称任何未运行能力已验证或性能提升。保留既有测试与数据，未改动权限边界（范围内操作复用授权，敏感/越界操作仍需确认）。

### T1（P0）原生默认入口与单一组合根

- 新增 `rivulet/desktop/native_composition.py`（`NativeCuaComposition` / `get_native_composition`）：一次创建 `BackgroundDesktop(persistent_helper=True)` 窗口提供器、`HostAuthorization`、`DesktopLease`、授权 UI 回调（默认 `request_desktop_consent`，可由宿主注入）、`SharedCuaService`、`BrowserSessionManager`、`TeachService`（含原生图像模型解释器）、共享 `SkillRegistry` 与 `NativeAdapter` 视图；共享资源（提供器、lease、技能库）生命周期独立于任务生命周期，`close()` 统一释放。
- `rivulet/desktop/native_adapter.py`：`NativeAdapter` 未显式传入 service 时通过共享组合根构建；`with_scope` 传递组合根；新增 `cua_windows` 只读窗口列表工具；`cua_pause`/`cua_resume`/`cua_cancel` 在宿主级适配器上控制全部活动任务作用域，在任务级适配器上仅控制自身作用域；`cua_browser` 与 `cua_teach_*`（含 `cua_teach_interpret`）统一走共享服务。
- `rivulet/desktop/controller.py`：`DesktopController` 新增 `cua_composition`、`stream_compat`、`set_cua_adapter`、`core_task_ids`、`cancel_task`；注入适配器后 `submit` 默认把普通桌面任务提交给共享 Core（`_submit_core_task` / `_run_core_task` / `_run_core_loop`），为每个任务创建独立 `HostScope(host="native", conversation_id, run_id=task_id)` 与取消信号，绑定 `SharedCuaService.bind_cancel`，任务结束只释放本作用域（`release_scope`）；`stop`/`close` 取消并等待本控制器拥有的 Core 任务。仅当 `stream_compat=True` 或 `RIVULET_DESKTOP_STREAM_COMPAT=1` 时走旧 `StreamRuntime`，未知状态不自动回退/重放。
- `rivulet/desktop/chat.py`：`ChatService` 接受 `cua_composition`，为每个对话请求创建独立作用域并绑定 `run.cancel.is_set`，请求结束释放该作用域；启用浏览器工具设置时注册 `ChatBrowserTools`（走共享 Core 浏览器状态机）；系统提示说明浏览器工具与未知状态处理。
- `rivulet/desktop/app.py`：`_setup` 创建共享组合根并注入 `DesktopController` 与 `ChatService`；`shutdown_daemon` 关闭并重置共享组合根；组合根创建失败记录诊断并保持显式兼容路径，不伪造能力。
- UI：原生「能力设置 → 电脑控制」展示实际 `status/code/route/reason_code/mode/capability/lifecycle/core_version/capabilities/details/error`，无编造能力；`TeachDialog` 通过组合根共享 Teach 服务与技能库。

### T2（P0）浏览器产品集成

- 新增 `rivulet/integrations/hybrid/browser_session.py`：`browser_guidance()` 中文可执行指引；`ControlledSessionTransport`（`backend_kind=controlled_playwright`）通过受控 `ControlledBrowserSession` 读取页面状态、查询 DOM 候选、映射 `navigate/click/fill/scroll` 并做文本/URL/标题后置条件核验；`BrowserSessionManager` 管理每作用域会话（自有/借用标记、显式 CDP 端点仅允许本地回环、拒绝通配/公网调试端口、不扫描端口；启动受控浏览器必须先获用户同意，独立确认类事件一律拒绝自动批准；释放时自有会话关闭、借用会话仅解除绑定）。
- `rivulet/integrations/hybrid/browser.py`：`BrowserAdapter` 实现 `observe/find/dispatch/verify/token_valid/authorize_instance/release_scope`；DOM token 绑定 origin/url/tab/instance 与 TTL；导航使旧 token 失效，同源更新 URL，跨 origin 必须 `reverify_origin` 重新征求同意；派发前重新核验目标唯一性与页面身份；结构化优先，无法取得图像时显式 `visual_unavailable` + `CAPABILITY_UNAVAILABLE`；缺少连接时 `BROWSER_CDP_UNAVAILABLE` + 指引。
- `rivulet/integrations/hybrid/service.py`：新增 `browser_open` / `browser_observe` / `browser_find` / `browser_action` / `browser_verify` / `browser_release`，与桌面动作共用回执、`RecoveryController` 未决阻断、lease 暂停检查与派发后重新观察；`browser_open` 在授权后生成首个 DOM token 供首次导航使用。
- 原生 `NativeAdapter._browser`、`ChatBrowserTools._core`（用户配置的允许网站，无需 CDP 参数；无授权连接返回指引）、DSH `DshWorker._handle_browser` 与插件 `rivulet_cua_browser`（`open/authorize/observe/find/target/dispatch/click/fill/navigate/scroll/verify/release/guidance/capabilities`）共用同一接口。

### T3（P1）Teach 视频理解

- `rivulet/integrations/hybrid/teach.py`：`sanitize_interpreted_steps` / `steps_to_annotations` 强制 `needs_review=true`，只保留 `action/target/target_candidates/params/parameter_candidates/preconditions/postconditions/time_range/evidence_frames/confidence`；过滤 UIA AutomationId、element_id、hwnd/pid、坐标与原始输入文本；`type` 仅写入 `{input_value}` 占位参数，模型猜测的文本/按键进入 `parameter_candidates`；`ModelProviderInterpreter` 与 `HostAgentInterpreter` 统一清洗。
- `TeachService.interpret` 按时间顺序分批（每批 1–3 帧）调用注入解释器并附带任务目标，合并步骤并标注批次与帧索引；`interpret_trajectory` 将结果转为可编辑草稿标注；未同意传输/无解释器/失败/无可用步骤时返回 `MANUAL_ANNOTATION_REQUIRED` 并保留人工标注路径。
- 原生：`native_composition.native_model_provider` 使用用户配置的当前激活模型（`build_llm(load_cfg())` + `LLMClient` + `EgressGuard`），要求模型输出 JSON 步骤；`TeachDialog` 新增「AI 理解视频」按钮（每次传输单独确认），草稿生成/保存/版本管理改用共享 `TeachService`/`SkillRegistry`（`skills` 目录与 DSH 共用）。
- DSH：`DshWorker._handle_core` 增加 `teach_interpret`/`interpret_video`/`teach_interpret_trajectory`（仅在 `allow_model_transfer=true` 时调用解释器）；插件 `rivulet_teach` 枚举同步增加。

### T4（P1）执行生命周期静态整改（仅静态确认缺陷）

- `authorization.py`：`atomic_json_transaction` 仅在 `mutate` 返回 dict 时持久化，修复 `bind_page` 拒绝时把授权文件覆盖为 `false`；`authorize_window` 对同作用域已授权同用途窗口复用授权，不重复弹窗，其他所有者仍拒绝；`bind_page` 支持单次 `allowed_origins`，拒绝跨 origin 覆盖；新增 `page_binding` / `reverify_origin`。
- `recovery.py`：`RecoveryController` 启动时从 `pending_receipts.json` 恢复持久化未决回执（按 scope+action_id 键存储），重启后仍阻断未核验动作。
- `observation.py`：观察/等待支持 `native_sink` 保留原生观测对象，并在开始处检查取消。
- `vision/background_pool.py`：停止常驻 helper 时 kill 后 `wait(timeout=2)` 回收；子进程 `stderr=DEVNULL` 避免未读取管道阻塞。
- `skills.py`：`SkillExecutor.run` 支持 `start_index` 续跑；每步从新观察提取 token；`UNDISPATCHED` 重试重新观察并重新解析目标；结果返回 `next_step_index`。
- `service.py`：以线程本地活动作用域 + 作用域授权表替代共享可变 `authorization.scope`；`cancel(scope=...)` 仅取消该作用域，无 scope 才全局；`release_scope` 仅释放该作用域授权/观测/原生观测/浏览器会话；`action` 仅 `UNKNOWN` 保持 `DISPATCHED_UNKNOWN`，未派发/失败正确关闭；`check_expectation`/验证器使用原生观测与作用域取消；`close` 仅在自有 provider 时关闭。

### 已接线入口

| 入口 | 文件 | 共享 Core 方法 |
|---|---|---|
| 原生桌面默认任务 | `desktop/controller.py` (`submit` → `_run_core_loop`) | `cua_windows`/`select`/`observe`/`find`/`action`/`batch`/`verify`/`wait`/`route` |
| 原生对话工具 | `desktop/chat.py` + `desktop/native_adapter.py` | `NativeAdapter.execute` → `SharedCuaService` |
| 原生对话浏览器工具 | `desktop/chat_browser.py` (`ChatBrowserTools`) | `browser_open`/`browser_action`/`browser_observe`/`browser_release` |
| 原生能力面板 / 示范学习 | `desktop/windows/capabilities.py`、`teach_dialog.py` | `NativeAdapter`、`TeachService`、`SkillRegistry` |
| DSH 工具 | `integrations/dsh_worker.py`、`plugins/rivulet-cua/{index.js,schema.js}` | `_handle_core` / `_handle_browser` → `SharedCuaService` |

### 未完成能力与已知限制

- 未运行任何测试、实机回归、模型 preflight、浏览器实机操作、视频理解准确率测量或技能试运行；以上改动仅经静态源码阅读与 `py_compile` 语法检查。
- 受控浏览器依赖环境中已安装的 Playwright 及浏览器；未自动安装浏览器、未实现 CDP 自动发现；原生 GUI 的授权回调默认使用系统确认框，未接入更细粒度的应用内授权面板。
- Teach 视频理解使用当前激活模型，未校验模型是否支持图像输入；若模型不支持图像或返回非 JSON，将返回 `MANUAL_ANNOTATION_REQUIRED`，需人工标注。
- DSH 侧视频理解需宿主 Agent 配合（`teach_get_frames` → 宿主理解 → `teach_annotate` 或 `teach_interpret` 且 `allow_model_transfer=true`）；未在 DSH 实机运行验证。
- 旧 `StreamRuntime` 视觉后端仅在显式 `stream_compat=True` / `RIVULET_DESKTOP_STREAM_COMPAT=1` 时启用；共享 Core 原生默认路径未实机验证。

### 桌面快捷方式（每版本自动指向最新构建）

- 独立版构建输出到 `C:\agents\rivulet-<版本号>\Rivulet\Rivulet.exe`；`Rivulet.exe --version` 输出 `rivulet.__version__`。
- 桌面 `Rivulet.lnk` 指向 `%LOCALAPPDATA%\Rivulet\launcher\launch_latest.ps1 -ShowChat`，启动器扫描 `C:\agents\rivulet-<x.y.z>` 并选择 `--version` 最高的可用程序；`locations.json` 的 `roots` 已包含 `C:\agents`。
- `Rivulet.spec` 显式打包 conda-forge Python 的运行时 DLL（`libexpat.dll`、`sqlite3.dll`、`libbz2.dll`、`liblzma.dll`、`ffi-8.dll`、`zlib1.dll`），修复在 venv 中构建时冻结版启动缺 `pyexpat` 依赖 DLL 的问题。
- 因此每个新版本只需提升版本号并构建到对应 `rivulet-<版本号>` 目录，快捷方式即自动启动最新版；如需重建快捷方式，运行 `Rivulet.exe desktop --install-shortcut`。

## 1.5.3

> 源码交付：仅完成静态源码与文档核对；未运行测试、实机回归、模型 preflight、技能试运行、桌面录制或科学实验。不宣称性能提升、泛化率或正式实验完成。保留既有测试、实验记录与历史数据，等待用户另行指示后验证。

### 共享 CUA Core（T1–T5 / P0 双入口一致性）

- 新增 `rivulet/integrations/hybrid/`：`contracts.py`、`router.py`、`authorization.py`、`observation.py`、`recovery.py`、`browser.py`、`teach.py`、`skills.py`、`service.py`。纯标准库加既有 `cua_schema` / `stream.screen`，不依赖 Qt、DSH、experiments、INTENTS、fixture、LocalPlanner 或 oracle。
- T1：将冻结实验契约与本地规则 Router 迁入正式模块；`experiments/hybrid_cua/contracts.py`、`router.py` 改为兼容 re-export，`live_runner.py` 改为引用正式模块。新增 `CapabilityRouter` / `select_capability`，显式选择 DOM、UIA、局部视觉、全图并输出稳定 `reason_code`；结构化唯一目标优先、歧义局部图、局部不足全图、能力缺失返回明确 `unsupported`。不使用模型自报置信度作为校准概率。
- T2：DSH 调用链（`dsh_background.py`、`dsh_worker.py`、`cua_schema.py`、`plugins/rivulet-cua/index.js`、`schema.js`）接入共享 Core。默认 `observe` 为 `semantic` 且不编码 JPEG；`screenshot` / `include_image` / 视觉定位显式转为 `region`/`full`；无 frame 不编码；视觉坐标动作必须持有当前有图 token；`wait_for_change` 显式采集同范围视觉基线，绝不对 `None` 计算差异；模式转换与每次观察生成新 token；保留 TTL、窗口身份、取消、授权与 UNKNOWN 阻断。回执增加 `route`、`reason`、`reason_code`、`mode`、`capability`、`lifecycle` 与脱敏 `metrics`；语义响应不携带图像。版本不匹配返回 `VERSION_MISMATCH`，不静默降级。
- T3：新增 `BrowserAdapter`（`BrowserTaskRunnerBackend` 兼容原生浏览器能力），提供统一 `target/observe/dispatch/verify`。仅连接用户明确授权的浏览器实例、标签页与 origin；拒绝全局调试端点与跨 origin 授权复用；派发前重新核验 DOM 目标唯一性与身份；导航或标签切换使旧 token 失效；缺少 CDP 时返回显式 `unsupported`，不静默抢占前台。
- T4：`RecoveryController` 明确区分 `UNDISPATCHED`、`DISPATCHED_UNKNOWN`、`VERIFIED`，限制恢复次数（默认 3）与时间（默认 60s）。仅可信内部验证器（`internal_observation`、`value_matches`、`file_state`、`application_state`、`window_dismissed`、`uia_property`）可解析 UNKNOWN；保存成功必须由真实可访问文件状态或应用状态证实，对话框关闭只按显式 `window_dismissed` 后置条件核验；无法证实保留 UNKNOWN 并提示用户，绝不自动重放；窗口身份变化需重新授权。实验 `resolve_by_oracle` 不暴露为模型工具，正式路径不调用它。
- T5：保留常驻 helper 与 one-shot 配置，正式 DSH 默认常驻；`background_pool.py` 关闭后不再自动重建（含 `_ensure_process` 关闭守卫），增加 `queue_wait_ns` 计时；记录单次真实观测总耗时、route、mode、图像字节与回执状态，不重复累计模型调用快照，不记录敏感文本或原始截图；路由与能力信息呈现在 DSH 工具回执中。

### 原生 / DSH 工具到 Core 方法映射

| 原生工具 | DSH 工具 | 共享 Core 方法 |
|---|---|---|
| `cua_window_select` | `rivulet_cua_window` | `SharedCuaService.select` |
| `cua_observe` | `rivulet_cua` (`observe`) | `SharedCuaService.observe` |
| `cua_find` | `rivulet_cua` (`find_element`) | `SharedCuaService.find` |
| `cua_action` / `cua_batch` | `rivulet_cua` (`action`/`batch`) | `SharedCuaService.action` / `batch` |
| `cua_verify` / `cua_wait` | `rivulet_cua` (`verify`/`wait_for_change`) | `SharedCuaService.verify` / `wait` |
| `cua_pause` / `cua_resume` / `cua_cancel` | `rivulet_cua_lease` | `SharedCuaService.pause` / `resume` / `cancel` |
| `cua_route` | `rivulet_cua_route` | `SharedCuaService.route_info` |
| `cua_browser` | `rivulet_cua_browser` | `BrowserAdapter.authorize_instance/target/observe/dispatch/verify` |
| `cua_teach_*` | `rivulet_teach` (`teach_*`) | `TeachService.start/pause/resume/stop/cancel/import_video/get_frames/annotate/extract/edit/register/history/open_panel` |
| `cua_skill_*` | `rivulet_skill` (`skill_*`) | `SkillRegistry.*` / `SkillExecutor.run` |

共享 Core 调用链：原生 `DesktopController.submit` → `ChatService._execute` → `NativeAdapter.execute` → `SharedCuaService`；DSH `index.js` → `WorkerClient` → `DshWorker.handle_request` → `BackgroundSessions` / `_handle_core` / `_handle_browser` → `SharedCuaService`。模型、Agent Loop、对话与记忆仍由各宿主自管。旧 `StreamRuntime` 桌面路径与浏览器工具在 `controller.py` 中显式标记为 `desktop_cua_compat` 兼容后端；未注入共享适配器时不静默绕过既有授权与验证。

### 完整 Teach 生命周期实现清单

- 采集：`TeachRecorder` + `NativeRecorder` 记录授权窗口鼠标、滚动、快捷键类别、焦点变化、UIA/DOM 语义目标和前后局部关键帧，单调时钟对齐并保存窗口身份、DPI、几何；`TeachService` 增加时长/事件/帧率/大小上限，原子保存清单、取消清理临时数据、异常保留可识别草稿；敏感窗口与密码字段不采集内容，输入优先参数占位符，无全局明文键盘日志。
- 视频导入：复用 FFmpeg 抽帧；限制文件大小、时长和采样数；`DemonstrationInterpreter` 接口支持原生模型 Provider 与 DSH Host Agent 结构化理解；仅在用户允许时向宿主模型传送必要帧；视频不伪造 UIA ID、按键或原始输入，不确定步骤标 `needs_review`，运行时重新观察并解析目标，不把视频像素坐标当桌面坐标。
- 表示与编辑：schema_version 1 版本化 JSON（兼容旧 Teach 并通过 `migrate_skill` 迁移），含适用窗口/应用、必要能力、前置条件、步骤依赖、定位候选、视觉锚点、后置条件、超时、恢复策略、来源与版本；声明式 `${param}` / `{{param}}` 绑定，禁止 eval、脚本与拼接命令；不固化 hwnd、token、绝对路径或敏感输入。
- 注册与共享库：`draft`/`needs_review`/`registered`/`disabled` 状态、纯数据校验、人工确认、重命名/版本修订/复制/禁用/删除/导入导出、原子写入与版本冲突处理、删除清理关联媒体并保留脱敏历史。保留用户主动选择的监督试运行安全门槛，本轮未实际启动试运行，不伪造通过记录。
- 运行与泛化机制：绑定参数、检查能力与作用域、取得 lease；每步通过共享 Router 重新解析目标并取得新观测；声明式条件分支与有限循环（上限 10），无界循环禁止；只有可信后置条件 VERIFIED 才推进依赖步骤；未派发可有限重新定位，已派发 UNKNOWN 仅恢复验证不重放；暂停/取消/人工接管立即停止后续派发；运行历史记录 revision、步骤状态、route、耗时、失败原因与恢复位置，不记录密码或原始敏感文本。
- 原生界面复用「能力设置 → 电脑控制」（窗口选择/授权、后台/前台模式、暂停/停止/恢复、能力与路由展示）与既有「示范学习」面板；DSH 可通过 `teach_open_panel` 打开同一原生面板完成本地授权与编辑，无需重新录制已注册技能。

### 未完成能力与已知限制

- 本轮未运行任何测试、实机回归、模型 preflight、技能试运行、实机录制或科学实验；泛化率、视频理解准确率与延迟改善均未测量，不作宣称。
- 原生 `ChatService` 默认仍使用 `StreamRuntime` 视觉后端；共享 Core 原生适配器已实现并注册等价工具，但需在宿主组装层注入 `NativeAdapter` 后才会成为默认执行路径（未静默切换未经实机验证的后端）。
- 浏览器 CDP 适配器需要用户显式提供已授权的本地实例/tab/origin 与传输能力；当前未内置自动发现或打开调试端口，未提供跨 origin 授权复用。
- 视频理解的 `DemonstrationInterpreter` 为注入接口；本轮未接入具体视觉模型，未提供真实视频推断准确率，缺少模型时只允许人工标注并保存 `needs_review` 草稿。
- 技能条件分支与有限循环支持纯声明式条件与计数上限，不支持任意脚本或动态代码；跨应用技能需逐窗口显式授权。
- 跨进程窗口 lease 与技能库使用 Windows 文件锁；非 Windows 平台仅用于无头静态/纯逻辑场景，未做跨平台实机验证。

## 1.5.2

- 完成 1.5.1 修复后实机回归：R05/R08 各 3/3 通过独立文件 SHA-256 校验，记录 `window_dismissed` 回执，明确区分对话框关闭、文件写入与 UNKNOWN 恢复；常驻 helper 单进程复用、取消/超时销毁重建、自有/注入 Provider 归属均通过验证。
- 修正 Round 01 统计口径：策略 A 支持任务 7/7（总体 7/8）、V 失败计数、模型调用去重；56.6% 标注为阶段成本诊断而非端到端 p50；新增可复现重算脚本，输出逐次端到端 p50/p95 与配对 bootstrap 置信区间。
- 新增只读模型额度预检、Oracle 泄漏审计与生产/实验边界审计；明确自适应 Router、CDP DOM Adapter 与 V/S/H/A 策略仅属于实验包，不是生产默认能力。DashScope 额度仍未恢复，正式 E1/E2 保持阻塞。
- 补齐 E3/E4 实机驱动与独立 Oracle 注入，执行限定范围的真实 Windows 兼容性/接管测量；人工物理接管、DPI 变更与 Teach 泛化实验按审计建议延后。
- 独立版与 DSH 插件版本均更新为 1.5.2，保持现有 CUA 协议与技能数据格式兼容。

## 1.5.1

- 增加混合 CUA 的语义、局部视觉观察及实验路由，提供独立校验和脱敏实验记录。
- DSH 后台窗口使用可回收的常驻 UI Automation helper，保留超时、取消和身份验证。
- 支持显式验证对话框已关闭或隐藏，保存结果仍需单独核验。
- 提供 Round 01 实机验证报告，模型实验和人工接管实验的阻塞情况见报告。

## 1.5.0

- Windows 后台 CUA 支持按窗口授权、窗口截图、UI Automation 语义操作和窗口消息派发。支持的操作无需移动用户鼠标，具体兼容性取决于目标应用。
- DSH 插件支持窗口选择、紧凑观察、有限步语义批处理及操作结果验证。状态不明时先重新观察，避免重复执行。
- 增加示范学习入口，支持原生录制、视频导入、参数化技能、试运行和版本化注册。
- 改进 Windows UI Automation 在独立 COM 线程和高 DPI 环境中的运行方式。
- 独立版与 DSH 插件的发行版本更新为 1.5.0，现有 CUA 协议与技能数据格式保持兼容。

## 1.2.0

- 引入窗口级后台 CUA、DSH 桥接与示范学习基础功能。

## 1.1.1

- DSH 插件改为单个持久本地 worker（JSONL stdio、协议握手、request_id 关联与心跳），不再每次动作启动新进程；保留 `--dsh-tool` 兼容路径。
- 截图 frame_id 扩展为 observation token，包含采集时间、窗口身份、显示器布局与目标区域状态；动作前由本地驱动核验，过期返回 STALE_OBSERVATION 并附新截图。
- 每个动作携带 action_id 与 NOT_EXECUTED / DISPATCHED / VERIFIED / UNKNOWN / FAILED 状态；后置条件验证不再把返回截图当作成功，UNKNOWN 先重新观察，禁止盲重试。
- 本地 worker 实现跨会话桌面租约、用户物理输入暂停、人工接管与释放；退出和取消统一释放按键及鼠标状态，不自动重放可能已执行的动作。
- 按动作运行时校验参数，统一 error/close/abort/timeout 幂等清理；附件保存失败不影响动作状态。
- 新增连续观察（5–15 FPS 环形缓冲、变化检测、按需局部截图与 UIA 语义目标）、observe/wait_for_change/verify 及可恢复的任务状态。
- 新增 Rivulet Teach：显式原生录制、FFmpeg 自适应抽帧导入、观察/推断分离的轨迹 schema、参数化技能与版本化校验/试运行/注册。

## 1.1.0

- 视觉代理按最新截图决定下一步，确认完成后结束。取消固定步数验证，保留用户原始目标。
- 每次请求仅携带最新截图，历史动作和观察保留为文字。
- 在工作区的 `history/timing` 目录记录每轮耗时，可按任务编号查找。

## 1.0.9

- 桌面助手气泡改用柔和的浅绿色细边框。

## 1.0.8

- 浏览器任务每次输入后重新观察，限制重复启动和窗口切换，检查输入焦点。
- 桌面助手气泡直接绘制高对比度的绿色边框。

## 1.0.7

- 桌面画面变化导致动作被拦截时，等待画面稳定后重新规划。视觉代理会避开无关截图浮层和通知。
- 桌面助手气泡跟随悬浮球的实际位置，缩短间距并加深边框。

## 1.0.6

- 为视觉规划和结果验证增加可取消的等待与输出超时，停止后丢弃迟到的动作。
- 对话中显示屏幕观察、模型等待、桌面操作和结果验证阶段。
- 原始记录增加视觉阶段与 HTTP 响应耗时，超时后不自动重发。

## 1.0.5

支持从 1.0.1 至 1.0.3 的旧后台迁移。启动时核查桌面任务、V3 任务及自动意图，确认空闲后通过旧版正常关闭接口切换。旧版无法原子锁定空闲状态，状态不明或发现活动任务时保留后台并提示处理。

## 1.0.4

- 启动时核对后台版本，支持通过空闲关闭协议安全切换后台。旧后台缺少该协议时提示手动停止。
- CUA 设置增加可编辑的禁止按键列表，默认禁止 Win+L、Ctrl+Alt+Del 和 Win+U。
- 增加 Ctrl+Alt+Shift+F12 紧急停止键，支持重新观察未发送的普通按键失败。
- 对未派发且明确可重试的电脑任务限制重试次数，独立显示电脑任务结果和失败原因。
- 修复非 ASCII 文本输入使用的剪贴板调用。

## 1.0.3

- 将「能力与上下文」入口改为「能力」，更新入口图标和窗口样式，移除 DSH 集成页。
- 调整桌面对话的消息排版、段落间距和代码块操作区。
- 增加本地原始调试记录，可查看模型请求、返回内容和工具活动。记录可能包含敏感信息。

## 1.0.2

- 修复新对话状态下省略号菜单被禁用的问题。
- 桌面对话新增能力与上下文入口，管理记忆、知识库、技能和项目约定。
- 桌面对话按需加载本地上下文，支持为项目关联目录。
- 桌面快捷方式默认打开完整对话窗口。


## 1.0.1

- DSH 插件启动轻量悬浮球，桌面工具由 DSH 调用，对话与规划由 DSH 管理。
- 悬浮球消息发送到选定的 DSH 对话。

## 1.0.0

- 增加本地 SKILL.md 发现与按需加载，保留 YAML 工作流技能。
- 增加工作区 SQLite 记忆与知识库，支持显式保存、检索、删除和按需加入模型上下文。
- 支持从项目根目录读取 AGENTS.md 约定。
- 增加与 DeepSeek Harness 的功能对照及本地扩展使用说明。

## 0.9.8

- Stream CUA 使用截图定位与目标区域比较，普通点击不再依赖 Windows UI Automation 控件身份。
- 画面变化时重新观察并有限重试，保留任务授权、取消和动作范围检查。
- 更新桌面助手反馈与光标显示。

