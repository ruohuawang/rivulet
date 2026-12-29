# Rivulet 与 DeepSeek Harness 功能对照

本文帮助使用者选择运行方式、了解功能边界，并查找对应的使用入口。DeepSeek Harness 下文简称 DSH。初次源码检查使用 `e018ed8b99eca2bef24dcd5299146e4e9ab002c4`，随后依据 [a27af8b](https://github.com/deepseek-ai/deepseek-harness/tree/a27af8b2726eccfcbdbffc1c79b5100248bb81bc) 的包说明复核功能变化。后一次复核覆盖包说明，尚未在该提交上运行 DSH 全套测试。两个项目均可按配置启用不同能力，安装了代码不代表当前会话已启用相应功能。

## 快速选择

| 使用场景 | Rivulet | DeepSeek Harness |
| --- | --- | --- |
| 编程、文件和命令任务 | CLI ReAct 智能体，提供文件工具、命令、子任务和审批配置 | 插件化工具、工作区文件、Shell、终端、LSP 和沙箱策略 |
| 操作真实桌面 | Stream CUA、截图与键鼠工具，提供桌面工作台和任务级授权 | 原生 Computer Use 支持 macOS、Windows，可通过 MCP 提供给其他客户端 |
| 操作网页 | 桌面对话可显式开启受站点范围限制的浏览器工具 | 搜索、抓取为独立能力；交互浏览器提供者属于实验性能力 |
| 长期任务 | 常驻服务包含任务队列、来源、计时器、工作流和持久状态 | Host 调度任务可跨重启保存，并向指定会话发送后续消息 |
| 扩展与集成 | 本地受信任扩展、工作流和 DSH CUA 桥接 | Cordis 插件、配置组合、MCP、SDK 和连接器 |

## 如何阅读状态

**已实现**表示仓库中存在相应运行代码或可调用接口，不保证在每种平台、配置或模型上可用。**可选**表示需要安装依赖、启用提供者或配置权限。**实验性**表示项目将其列为实验能力。**部分实现**表示存在组件或样板，完整用户流程尚未接入。**未见对应实现**表示在本次检查的仓库中未找到等价的专用能力，仍可通过其他工具完成部分任务。

## 运行、配置与模型

| 功能 | Rivulet | DSH |
| --- | --- | --- |
| 运行入口 | 已实现 CLI、纯文本、Stream、Qt 桌面和本地后台 | 已实现 Web、Desktop、headless、ACP 和 SDK 等配置模板 |
| 平台 | Python 包声明支持 Windows、macOS、Linux；桌面授权和 UIA 的实现重点为 Windows | Web/CLI 运行于 Node；原生桌面操作提供 macOS、Windows 后端，沙箱依平台而异 |
| 安装与配置 | `rivulet init`、`doctor`、`config path/show/get/set`；配置文件和环境变量 | `dsh` 配置模板、profile、Cordis patch、设置与凭据服务；Web 插件管理 |
| 模型接口 | OpenAI 兼容接口、模型别名和默认/内网模型区；流式与非流式请求 | DeepSeek API Key、账户认证、pi-ai 配置的其他提供者；流式协议和请求重试插件 |
| 模型选择 | CLI、Stream 和桌面共享配置，桌面提供模型设置 | 会话模型选择、辅助模型选择和提供者注册；具体模型能力取决于配置 |
| 提示与上下文 | 根目录 AGENTS.md、规划、工作记忆、目标、技能及允许注入的知识记录参与提示组装 | 系统提示段、工作区指令、时间上下文、引用与技能可由插件贡献 |
| 用量与压缩 | 记录用量并按估算窗口压缩历史；Stream 保留近期截图并摘要旧历史 | 用量计量、上下文压力估算和压缩插件；默认在窗口剩余 10% 或 32,768 token 时触发压缩，取较大的剩余量；支持 `/compact` 和溢出恢复 |

## 智能体与任务协作

| 功能 | Rivulet | DSH |
| --- | --- | --- |
| 执行循环 | 已实现 ReAct、流式工具调用、轮数限制、截断工具调用处理、打断与轮间引导 | 已实现可替换 AgentLoop，支持步骤、回合、流式响应、工具和输入队列 |
| 工具注册 | `ToolRegistry` 注册工具并生成调用定义，生产调用可接入 Effect 门禁 | `ctx.tools` 提供注册、执行和前后置事件，工具随插件生命周期注册与卸载 |
| 文件与命令 | `read/write/edit/grep/cmd`；命令可启动子进程，配置审批 | 文件读写与发现、Shell、持久 PTY；可选本地或 SSH 执行环境 |
| 子智能体 | `cmd` 的 spawn 模式支持子智能体及结构化输出约束 | 子智能体可在进程内运行，也可通过 ACP、Codex、Claude Code 或 DSH SDK 提供者运行；支持继续、列举和中断 |
| 团队协调 | DAG 与图工作流可组织多个节点，包含并行节点实现 | 可选 Agent Teams 提供共享任务板和任务工具，子智能体消息与发现另有接口 |
| 用户提问 | `ask` 回调和桌面审批交互 | `ask_user_question`、审批服务和直接执行的斜杠命令 |
| 技能 | 支持 SKILL.md 按任务选择与显式加载，旧版 YAML 技能仍可构建 DAG | 技能提供者注册、目录发现和模型加载工具，可由本地或连接器贡献技能 |
| 计划与目标 | 会话规划文件、目标和工作记忆可持久化；工作流可绑定任务 | 计划协作、同会话目标生命周期和模型待办工具各由插件提供 |
| 工作流 | `patterns.py` 与 `oaf/core_lite.py` 支持图、路由、循环、并行、校验和子流程；常驻服务另有版本化工作流 | 插件和 preset 可组合智能体能力；团队任务和目标可协作执行。未见与 Rivulet OAF 相同的专用图执行格式 |
| 定时执行 | 常驻服务包含计时器、调度器、任务暂停/恢复/取消和来源适配器 | Host 持久化周期任务，支持创建、编辑、暂停、恢复、删除和立即运行；到期向会话投递消息 |
| 主动观察 | 来源代码包含用户命令、计时器、桌面变化、本地文件变化和 GitHub 提交；来源启用受配置限制 | 已实现定时跟进；未见与 Rivulet 桌面像素变化监听相同的默认功能。IM 接入属于实验性插件 |
| 持久记忆 | 工作区 SQLite 记忆与知识库支持显式管理和相关记录召回；另有文本工作记忆及常驻服务 | 会话持久化与检索已实现；未见与 Rivulet 常驻记忆分类完全相同的专用记忆服务 |

## 桌面、网页与文档

| 功能 | Rivulet | DSH |
| --- | --- | --- |
| 桌面视觉 | Stream 按帧抓屏，模型输出逐行动作 DSL，支持点击、输入、滚动、拖动等 | Computer Use 通过平台原生提供者观察与操作应用窗口，注册窗口和应用能力 |
| 动作循环 | Stream 有快动作、慢反思、循环检测、后台屏幕差分和取消 | Agent 循环调用 Computer Use 工具；未见同一套逐行 DSL 快慢循环 |
| 坐标与窗口 | 支持帧坐标转换、窗口查询与激活；Stream CUA 根据截图定位并核对目标区域，普通动作无需 UIA 控件身份 | Windows UI Automation、macOS 原生执行及桌面权限控制；窗口预览在 Desktop 中提供 |
| 桌面入口 | Qt 桌面助手、对话窗口、工作台、快捷键和审批；旧 Tk 入口兼容转发 | Web UI 和 Electron Desktop；可选 Computer Use 与窗口预览 |
| 浏览器操作 | 桌面对话可启用 Playwright，提供导航、读取、滚动、点击、填入工具；按任务授权和站点范围控制 | 浏览器提供者注册支持 Playwright MCP、Chrome DevTools MCP、Stagehand 等实验方案 |
| 网页搜索和获取 | 浏览器任务可在允许的网站中操作网页；未见与 DSH 对等的独立通用搜索/抓取工具组 | `web_search`、`web_fetch`，提供 DeepSeek 和匿名 HTTP 等后端，能力取决于提供者 |
| 附件与办公文件 | 桌面附件引用、受控读取及范围限制；模型外发另有授权，支持的格式由解析器决定 | 附件内容寻址存储；Office 渲染、转换、工作簿重算工具在加载相应技能后使用 |
| 设计界面 | Qt 原生工作台和 Organic Flow 助手已实现 | Web 组件与插件组成会话、设置、工具卡片等界面 |

Rivulet 桌面版使用 Qt 工作台，界面可随任务状态更新。桌面操作需要交互式 Windows 会话和支持视觉输入的模型。

Rivulet 附件文本解析包含 PDF、DOCX、XLSX 及多种文本格式。图片需要通过显式授权的视觉通道处理。DSH 的 Office 服务面向已授权文件提供渲染、转换和工作簿重算，运行环境需有对应引擎。两者的文件格式支持和输出方式应按具体工具核对。

## 会话、权限与恢复

| 功能 | Rivulet | DSH |
| --- | --- | --- |
| 会话存储 | CLI 历史和工作记忆文件；后台使用 SQLite Journal、任务与事件投影 | 追加式会话事件，可选 JSONL 或 SQLite 后端，支持恢复、分叉和导出 |
| 历史检索 | 工作区历史与记忆提供文本记录和召回 | 会话查询支持有界读取和谱系；独立搜索服务提供全文索引，面向模型的历史搜索工具为实验性可选项 |
| 运行隔离 | 工作区执行租约和桌面会话互斥，限制同一物理桌面上的冲突 | Agent 和会话各自有作用域，子智能体提供者可在同进程或外部进程运行 |
| 权限审批 | EffectRuntime 统一处理受控副作用；桌面/浏览器任务授权绑定目标、期限及动作类别，敏感或未知上下文可要求确认或拒绝 | 单次审批、权限预设和沙箱策略；没有审批答复者时拒绝相关请求 |
| 命令约束 | CLI 审批、受控执行及权限策略；Stream DSL 固定动作集合 | Linux bwrap/Landlock、macOS Seatbelt、Windows 受限令牌等沙箱后端，具体限制依平台与策略 |
| 外发控制 | 附件本地读取和向模型外发分别授权，绑定任务、附件摘要、范围与目标 | 凭据引用、附件校验、工作区文件授权及模型提供者配置；未见与 Rivulet 同名的附件双授权流程 |
| 中断与恢复 | 任务暂停、取消、恢复、Effect 状态记录和崩溃后恢复；未知执行结果需要核对 | Agent 取消、会话重载、检查点和持久事件；具体副作用恢复依插件及后端 |
| 可观测性 | 本地事件流、任务状态、审计记录、工作台活动投影 | 会话事件、用量与统计、可配置 OpenTelemetry 报告、反馈入口 |

### 执行与安全边界

Rivulet 常驻调度器默认使用两个 Run worker，单任务不并行执行多个 Run，桌面执行另有跨进程互斥。暂停会在协作边界保存状态，恢复创建新的 Run。任务取消需要外部操作返回或检查取消信号，无法保证立即终止所有调用。桌面和浏览器授权只覆盖已核验的任务范围，遇到未知目标或敏感操作可能需要单独确认或拒绝。

DSH 的文件策略可启用先读后改，Shell 和持久终端可以使用平台沙箱。Linux、macOS、Windows 的执行限制和依赖不同，部署时应检查实际启用的提供者与权限预设。SSH 提供远程文件、进程和沙箱执行能力，需要配置远程连接。两套系统的审批范围和系统级隔离能力各有边界，使用者仍应审查高权限操作。

## 扩展、接口与集成

| 功能 | Rivulet | DSH |
| --- | --- | --- |
| 扩展机制 | `ExtensionRegistry` 注册受信任的来源、执行器、工具、渲染器与界面组件，支持卸载 | Cordis 插件可注册服务、事件与可撤销的贡献；profile 和 bundle 控制组合 |
| 运行时扩展 | 扩展须来自可信本地来源，模型不能安装插件 | 插件管理器安装和启停插件；另有模型参与运行时挂载/卸载的扩展能力，受部署配置限制 |
| 外部工具 | 本地工具注册与受控工作流可扩展；未见通用 MCP 客户端入口 | MCP 服务管理与工具暴露，可配置外部服务器；Computer Use 另有 MCP stdio 服务入口 |
| 外部客户端 | 本地 HTTP/SSE、事件订阅及任务接口；DSH 插件可桥接 Rivulet CUA | TypeScript、Python SDK 通过 JSON-RPC 启动和控制 DSH；ACP 面向自动化客户端 |
| 连接器 | 来源适配器和浏览器可连接特定来源；GitHub 提交来源需按配置启用 | 飞书、钉钉、企业微信、腾讯会议、Linear、Notion、腾讯文档等连接器按需安装 |
| 消息机器人 | 未见与 DSH IM 插件相同的机器人管理入口 | 飞书/Lark、QQ 等 IM 机器人接入属于实验性能力 |
| 服务接口 | 本地 HTTP/SSE 提供任务、停止、状态、事件、配置与帧接口；常驻服务提供版本化任务与工作流接口 | Web 通过 RPC 和事件流连接 Host；SDK/ACP 提供独立客户端接口，实验性 LiveShare 可共享会话 |
| 桥接 | `plugins/rivulet-cua` 可将任务与截图接入 DSH，依赖 Rivulet Windows 程序和可接收图像的 DSH 模型 | 插件使用认证回环连接，截图可能进入 DSH 附件存储；需保持 DSH 和模型服务可用 |

### 可选的协作与交互能力

DSH 提供默认关闭或实验性的语音输入、朗读、侧边分支对话和 LiveShare。语音输入需要配置识别提供者，朗读需要合成提供者。LiveShare 需要单独部署服务，所有者可选择查看或受限写入，并单独控制分叉。实验性 Auto Review 可在每次工具调用前使用模型审核，仍可能误判并产生额外用量。Rivulet 的桌面任务授权由本地策略和用户决定，未见等价的模型自动审核或多人共享会话入口。

DSH 还可用 `present` 显式交付文件，并在每轮结束时展示工作区变更及差异，变更记录需要 Git。Rivulet 提供输出目录、任务附件和活动记录，未见与该工具等价的逐轮变更交付界面。

## 开发工具与验证

| 功能 | Rivulet | DSH |
| --- | --- | --- |
| 代码导航 | 文件搜索、读取与编辑工具，可通过命令运行项目检查；未见专用 LSP 工具 | `lsp` 工具支持定义、引用、实现和悬停信息，需自行配置语言服务器 |
| 修改文件 | CLI 提供写入和编辑，受所配置的审批和 Effect 策略约束 | `read`、`read_image`、`write`、`edit`、`apply_patch`、`glob`、`grep`；可启用先读后改 |
| 后台进程 | 命令工具可后台运行，常驻服务管理任务状态 | 后台作业工具支持查询和停止；实验性持久 PTY 工具支持跨调用交互 |
| 自动化接口 | Python 模块可调用智能体、工作流和常驻服务；本地接口可供客户端接入 | TypeScript、Python SDK 使用 JSON-RPC；ACP 服务面向支持该协议的客户端 |
| 测试与评估 | 单元测试、桌面与浏览器策略测试、任务评测脚本和模拟 Stream 模型 | 单元、端到端、快照重放、Web 和性能测试；部分真实模型测试需要凭据 |

模拟测试可以验证协议与控制逻辑。评估真实桌面任务时，还需具备交互桌面、对应模型和操作系统权限。项目中的测试通过记录不能直接代表跨平台任务成功率。

## 使用入口

Rivulet 可从源码安装后运行下列命令。桌面功能需安装对应可选依赖。

```powershell
python -m pip install -e ".[desktop,vision]"
python -m rivulet init
python -m rivulet doctor
python -m rivulet cli --plain "解释当前项目"
python -m rivulet stream --serve
python -m rivulet desktop
```

DSH 使用其 README 中的 Node.js 安装要求。Web 启动命令如下。

```sh
npx @deepseek-ai/dsh web
```

使用 Rivulet CUA 桥接时，先安装完整的 Rivulet Windows 应用目录，再按 [桥接插件说明](../plugins/rivulet-cua/README.md) 安装匹配版本的插件。会话需要选择支持图像输入的模型。启用插件后只启动悬浮球；DSH 管理对话和规划，Rivulet 提供桌面工具。多个对话打开时请在悬浮球选择目标。

## 进一步阅读

- [Rivulet 使用与配置](../README.md) 和 [统一 CUA 使用说明](UNIFIED_CUA.md)。
- [Rivulet 插件桥接说明](../plugins/rivulet-cua/README.md)。
- [DSH 项目入口](https://github.com/deepseek-ai/deepseek-harness#readme)、[架构说明](https://github.com/deepseek-ai/deepseek-harness/blob/a27af8b2726eccfcbdbffc1c79b5100248bb81bc/docs/architecture.md)和[包组目录](https://github.com/deepseek-ai/deepseek-harness/blob/a27af8b2726eccfcbdbffc1c79b5100248bb81bc/packages/README.md)。
- DSH 的[桌面操作](https://github.com/deepseek-ai/deepseek-harness/blob/a27af8b2726eccfcbdbffc1c79b5100248bb81bc/packages/computer-use/README.md)、[浏览器提供者](https://github.com/deepseek-ai/deepseek-harness/blob/a27af8b2726eccfcbdbffc1c79b5100248bb81bc/packages/browser-use/README.md)、[实验能力](https://github.com/deepseek-ai/deepseek-harness/blob/a27af8b2726eccfcbdbffc1c79b5100248bb81bc/packages/experimental/README.md)、[调度](https://github.com/deepseek-ai/deepseek-harness/blob/a27af8b2726eccfcbdbffc1c79b5100248bb81bc/packages/schedule/README.md)和[沙箱](https://github.com/deepseek-ai/deepseek-harness/blob/a27af8b2726eccfcbdbffc1c79b5100248bb81bc/packages/sandbox/README.md)说明。

本表不提供模型成功率或性能排名。实际效果取决于模型、权限、平台和任务，跨项目性能比较需要在相同任务和环境下测量。
