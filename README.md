# Rivulet — persistent realtime intelligence

> **Rivulet** 是一个实时、主动型个人智能体（realtime agent / stream input / proactive personal agent）：
> 持续观察屏幕与任务流，用流式动作 DSL 实时操作电脑，并以 **Organic Flow 三层流体角色**（Qt AmbientWindow）常驻在你身边。
>
> **原型与归属**：Rivulet 的原型是 **wangruohua** 开发的通用智能体 **gpa（General Purpose Agent）**——以 ReAct + tool-calling 为核心的 CLI 智能体（文件 / 命令 / 办公文档 / 17 个桌面视觉工具）。Rivulet 在保留 gpa 内核的基础上，参考 **Opensky**（桌面常驻形态 + 无头 CLI）与 **MiniSkydive**（实时流式快慢双循环 CUA），扩展为 **双模式（CLI + Stream CUA）+ 一个特色功能（电子桌宠）**，并补齐开源发布所需的配置分层、环境变量、`init / doctor / config` 子命令与打包配置。
>
> | 组成 | 命令 | 核心机制 | 适合的任务 |
> | --- | --- | --- | --- |
> | **CLI 模式** | `rivulet cli` | ReAct 循环 + `tool_calls` + 原子工具/技能/记忆 | 写代码、读写文件、跑命令、生成 Word/Excel/PPT |
> | **Stream CUA 模式** | `rivulet stream` | 实时屏幕帧流 + 行式动作 DSL 流式执行 + 快慢双循环 + 事件流 | 看屏幕操作 GUI：点击、输入、快捷键、拖拽、滚动 |
> | **桌面流体角色**（特色功能，默认） | `rivulet desktop` / `rivulet-desktop` | PySide6 Qt AmbientWindow：默认 56×56 独立三层流体角色，悬停 160ms 展开 144×56 胶囊，点击打开 QuickCommand，经 daemon 驱动任务与审批 | 随时唤起快捷指令、查看七态流体反馈与审批风险 |

### 核心卖点

1. **双模式共用一个内核、一套配置、一个模型端点**：CLI 负责文件 / 命令 / 办公，Stream CUA 负责看屏操作 GUI；桌面快捷输入直接提交电脑操作任务，普通对话的浏览器工具可在工具设置中配置。
2. **流式行式动作 DSL，而不是等完整 tool_call**：模型边生成边执行——每个换行即一个可执行动作（`click 320 240`、`type "..."`、`key enter`），不必等 JSON 闭合；解析器带行截断防线、坏行动作不执行、`pixel / norm1000` 坐标统一映射，且动作白名单天然不含 shell。
3. **快慢双循环 + 循环检测**：快循环低延迟逐行动作；`done` / 连续快跑上限 / 动作循环时触发慢思考 JSON 反思（完成度、是否继续、下一步计划），避免「点爽了停不下来」和「以为完成了其实没完成」。
4. **主动观察的雏形**：后台观察线程按固定间隔抓帧做 64×36 视觉差分，超过阈值发事件；设置 `watch_goal` 并打开 `proactive_watch` 后可自动派发任务——从「你问它答」走向「它盯着、该出手时出手」。
5. **Organic Flow 桌面角色（特色功能，默认）**：PySide6 Qt `QPainterPath` 绘制三层交错细线流体角色（无五官/高光/玻璃质感），七态颜色/振幅/速度插值，支持减少动态静态关键帧；默认独立悬浮、悬停展开胶囊、点击弹出 QuickCommand，不引入 Electron / WebView / 视频素材。旧 Tkinter `RobotPet` 仅保留为兼容源码类，默认入口已废弃卡通桌宠并统一转发到 Qt。
6. **本地优先、模型无关、可嵌入**：任意 OpenAI 兼容端点（DeepSeek / OpenAI / 自建网关 / 本地 vLLM）；配置分层（环境变量 > 用户配置目录 > 模板）+ `init / doctor / config`；标准库 HTTP + SSE 服务与实时看板，方便接到自己的 UI 或 IM。

### 30 秒上手

```bash
pip install "rivulet-agent[all]"            # 或从源码：git clone ... && pip install -e ".[all]"
rivulet init                                # 交互式写入 API Key（落在用户配置目录，不进仓库）
rivulet doctor --ping                       # 自检：配置 / 模型 / 工作区 / 依赖 / 连通性
rivulet cli --plain "你好"                   # CLI 模式
rivulet stream --dry-run "点击屏幕中央"       # Stream CUA（真实模型，动作只记录）
rivulet desktop --install-shortcut          # 创建桌面「Rivulet」快捷方式（Organic Flow Qt 入口）
```

在 Windows 源码目录可运行 `C:\Python313\pythonw.exe -m rivulet desktop` 常驻桌面，或追加 `--show-chat` 同时打开对话窗口。重复启动新版会唤起已有实例的快捷面板。首次从旧版升级时，请先在旧版托盘菜单中选择退出，以释放全局快捷键并关闭旧浮层。标题栏显示当前版本号。

不想写配置文件也可以直接用环境变量（优先级最高）：

```bash
export RIVULET_API_KEY=sk-xxx
export RIVULET_BASE_URL=https://api.deepseek.com
export RIVULET_MODEL=deepseek-chat
```

> 命名说明：GitHub 仓库 / 项目名为 **Rivulet**；PyPI 上 `rivulet` 已被一个无关的 Redis 消息代理占用，因此发行名为 **`rivulet-agent`**（`pip install rivulet-agent`），导入名与命令行均为 `rivulet`。

---

## 目录

1. [总体架构](#1-总体架构)
2. [对 Opensky 与 MiniSkydive 的借鉴与取舍](#2-对-opensky-与-miniskydive-的借鉴与取舍)
3. [CLI 模式技术原理](#3-cli-模式技术原理)
4. [Stream CUA 模式技术原理](#4-stream-cua-模式技术原理)
5. [电子桌宠（特色功能）技术原理](#5-电子桌宠特色功能技术原理)
6. [配置参考](#6-配置参考)
7. [快速开始](#7-快速开始)
8. [测试与验证](#8-测试与验证)
9. [已知边界与设计取舍](#9-已知边界与设计取舍)
10. [文件清单](#10-文件清单)
11. [归属与致谢](#11-归属与致谢)

---

## 1. 总体架构

### 1.1 目录结构

```text
rivulet/                          （仓库根）
├── pyproject.toml             ★ 打包配置（setuptools；脚本入口 rivulet / rivulet-desktop）
├── .gitignore                 ★ 排除 config.yaml、运行时产物、eval/work 等
├── README.md                  ★ 本文档
├── tests/                     ★ 56 个 unittest
│   ├── test_stream.py            Stream 引擎 / 服务（25）
│   ├── test_modes.py             入口 / 工厂 / CLI / 电子桌宠 GUI（10）
│   └── test_config.py            配置分层 / 环境变量 / init·doctor·config（21）
└── rivulet/                   包目录
    ├── __main__.py               python -m rivulet → entry.main()
    ├── entry.py                 统一入口：init / doctor / config / cli / stream / desktop
    ├── paths.py              ★ 路径解析：用户配置目录 / 工作区 / 包内资源（仅标准库）
    ├── commands.py           ★ 运维子命令：init 向导 / doctor 自检 / config path|show|get|set
    ├── conf.py                  配置层：分层读取、环境变量覆盖、模型构建、脱敏、字段写回
    ├── factory.py               智能体工厂：按配置装配 Agent + 原子工具 + vision 工具
    ├── plain.py                 CLI --plain 无头纯文本模式
    ├── cli.py                   原有 Textual TUI（复用 conf / factory）
    ├── core.py                  内核：LLMClient / AgentLoop / ToolRegistry / Memory / Agent / EventBus …
    ├── patterns.py              原有编排模式（DAG / 图引擎）
    ├── tools.json / oaf_schema.yaml
    ├── config.example.yaml   ★ 配置模板（首次运行自动播种到用户配置目录）
    ├── vision/                  17 个桌面工具（坐标协议 v2）
    ├── stream/                  Stream CUA 引擎（actions / screen / prompts / llm / executor / runtime / server / console）
    ├── desktop/                 电子桌宠（pet / icon / shortcut / assets）
    ├── oaf/                     独立部署包模板与轻量引擎（oaf/config.example.yaml 为模板）
    └── eval/                    评测脚本（eval/work 运行产物不入库）
```

运行时工作区与包目录解耦，默认 `~/rivulet-workspace/`（`RIVULET_WORKSPACE` 可覆盖），包含 `plan / history / memory / knowledge / skill / undo / working_memory / goals / input / tmp / output / screenshots / desktop` 等数据目录。

### 1.2 分层视图

```mermaid
flowchart TB
    subgraph 入口层
        A1["rivulet cli"] --> E["entry.py"]
        A2["rivulet stream"] --> E
        A3["rivulet desktop"] --> E
    end
    subgraph 形态层
        E --> C1["cli.py（Textual TUI）"]
        E --> C2["plain.py（纯文本 REPL/管道）"]
        E --> C3["stream/console.py（终端流式客户端）"]
        E --> C4["desktop/pet.py（电子桌宠）"]
    end
    subgraph 引擎层
        C1 & C2 --> F["factory.py → core.Agent / AgentLoop"]
        F --> V["vision/（17 个工具，坐标协议 v2）"]
        C3 & C4 --> R["stream/runtime.py（StreamRuntime）"]
        R --> P["actions.py 解析器 + screen.py 帧管线"]
        R --> X["executor.py → vision.act"]
        R --> L["llm.py StreamLLM"]
        R --> S["server.py HTTP + SSE"]
    end
    subgraph 基础设施
        CF["conf.py（config.yaml / 模型区）"] --> F & R
        BUS["core.EventBus / LLMClient"] --> F & L
        DESK["desktop/icon.py + shortcut.py"] --> C4
    end
```

### 1.3 设计原则

1. **内核不动，外围扩展**：`core.py`、`patterns.py`、`vision/` 的行为保持不变；新模式只通过 `conf.py` / `factory.py` 复用它们。
2. **三种形态共享一套配置**：CLI 与 Stream CUA 都从 `config.yaml` 的 `llm.mode / llm.model / models` 解析当前激活模型；`/config set` 写回后对三种形态都生效。
3. **无 Textual 依赖的模块保持轻量**：`conf / factory / stream / desktop` 不导入 `textual`，可在 `pythonw` 无控制台环境或最小依赖环境运行。
4. **动作白名单**：Stream CUA 的动作集合是固定 DSL，模型不能借它执行 shell 或任意代码；`Rivulet stream` 默认只允许屏幕/键鼠动作。

---

## 2. 对 Opensky 与 MiniSkydive 的借鉴与取舍

| 维度 | Opensky（Electron，JS） | MiniSkydive（Python + Swift/Kotlin） | 本改造（Rivulet） |
| --- | --- | --- | --- |
| 运行形态 | 桌面 App（菜单栏/托盘 + 悬浮条）+ `opensky-cli` 无头 CLI | 常驻 HTTP/WS 服务 + macOS/Windows/Linux/Android 客户端 + 插件 | 单 Python 包三形态：`cli`（TUI / 纯文本）/ `stream`（终端或 HTTP+SSE 服务）/ `desktop`（Tkinter 电子桌宠） |
| 动作协议 | JSON 动作步骤（`validate` 白名单 + 归一化 0..1000 坐标 + 批前整体校验） | 行式 DSL（`click/type/say/done/...`），token 到行边界立即执行 | 行式 DSL 白名单子集（12 类动作），`pixel` 帧坐标或 `norm1000` 归一化坐标可选 |
| 决策循环 | 模型 → 动作批次 → 执行器（带指针守卫、审批、目标校验） | **快循环**（无 CoT 流式动作）+ **慢思考**（PostActionReflector 严格 JSON）+ 屏幕观察触发 | **快循环**（流式 token → 行解析 → 同步执行 → 新帧观察）+ **慢反思**（JSON 契约，`done`/burst/循环/步数上限触发） |
| 屏幕感知 | 截图 + 本地目标定位 + 缩放/放大 | 后台观察线程、视觉差分、变化触发 | 后台观察线程 + 64×36 灰度平均绝对差 + `watch.change` 事件 + 可选主动观察 |
| 服务接口 | Electron IPC；headless CLI 支持 `--json` 输出 | `127.0.0.1:8790` HTTP + WebSocket，`/v1/config` 热切换 | 纯标准库 `ThreadingHTTPServer`：`/v1/task`、`/v1/stop`、`/v1/status`、`/v1/events`（SSE）、`/v1/frames/latest`、`/v1/config` + 内置看板 |
| 常驻界面 | 桌面悬浮条（240×42，随状态伸缩） | macOS 悬浮胶囊 + 墨迹覆盖层 + 字幕条 | Tkinter 无边框透明置顶**电子桌宠**：Canvas 矢量绘制、动画状态机、拖动、点击弹气泡下任务 |
| 安全模型 | 14 个动作白名单、不跑 AI 写的 shell、敏感动作先问 | 动作白名单 + 可选的慢思考 bash 工具 | Stream 动作白名单、无 shell；CLI 模式沿用 `tools.*.approval` 审批；`--dry-run` / `--mock` 零副作用自测 |

**没有照搬的部分**：Opensky 的 Electron 多供应商/语音/本地模型、MiniSkydive 的语音 ASR/VAD、跨软件长程记忆与 macOS 原生墨迹层，均不在本次范围；本改造聚焦「双模式智能体 + 可点击下任务的电子桌宠」。

---

## 3. CLI 模式技术原理

CLI 模式就是 Rivulet 原有内核，本次只做了「配置/工厂抽离」与「新增纯文本前端」，原理如下。

### 3.1 ReAct 循环与流式协议

`core.AgentLoop._inner()` 是单回合的 ReAct 循环：

```text
full = [system] + messages
while TurnBudget(max_turns).consume():
    if interrupt_event.is_set(): → stop_reason="interrupted"
    inject_steer()                        # 轮间注入用户运行中插入的消息（A 点）
    resp = llm.chat_stream(expand_image_markers(full), tools=tool_defs, on_token=…)
    if resp.failed: 重试 ≤ max_retries，否则返回 error
    if resp.tool_calls:
        追加 assistant(tool_calls)
        if finish_reason == "length": 每个调用注入"截断未执行"错误，连续 2 轮则终止
        多个调用且不含串行工具 → 线程并行执行；含串行工具（vision 动作）→ 顺序执行
        每个结果追加 role="tool" 消息，continue
    追加 assistant(content)
    if inject_steer(): continue           # 停前检查（B 点）
    return LoopResult(content, full, stop_reason)
```

**流式解析（`LLMClient._stream_impl`）**：

- 请求 `stream: true`，逐行读取 SSE：只处理 `data: ` 前缀；`[DONE]` 结束；JSON 解析失败的 chunk 跳过。
- `delta.content` 增量拼接并通过 `on_token` 回调实时输出；`delta.reasoning_content` 单独收集、**不**进入 `on_token`（避免思维链与正文混淆）。
- `delta.tool_calls` 按 `index` 累积 `id / function.name / arguments`（参数 JSON 可能被拆成多个分片），结束后按 index 排序还原为 `ToolCallPayload` 列表。
- 每行边界检查 `interrupt_event`，实现 `/break` 的秒级打断。
- 外层 `_chat_retry` 对 5xx / 超时 / 连接错误做线性退避重试（`retry_delay × (attempt+1)`）。

**工具参数与截断防线**：`_load_tool_args` 对空参返回 `{}`、对非法 JSON 或非对象返回 `None` 并注入显式错误；`finish_reason == "length"` 时所有工具调用一律不执行（避免被截断的 `write`/`cmd` 参数被静默执行）。

**上下文压缩（`Agent.compact`）**：`_estimate_usage() = len(json(messages).encode()) // 3 / context_len`，超过 `compact_ratio`（默认 0.8）时调用 LLM 生成 ≤200 字摘要，用摘要替换旧消息并保留最后一条 user 消息；多次压缩的摘要接力融入下一次摘要，防止信息逐次丢失。

### 3.2 工具、提示词与持久化

- **原子工具**（`tools.json` + `Agent._register_atomic_tools`）：`read` / `write` / `edit` / `grep` / `cmd`。`cmd` 有三种模式：`shell`（子进程，带超时，可后台）、`spawn`（子智能体，支持 `schema` 结构化契约与内网模型路由）、`ask`（向用户提问，走 `set_ask_callback`）。
- **系统提示词组装**（`Agent._format_system_prompt`）：基础提示 + 当前会话路径 + Working Memory 内容 + 规划文件 + `.rivulet.md`（兼容 `.gpa.md`）项目约定 + `<工作区>/skill` 与 `<工作区>/knowledge` 清单 + 活跃 Goal + 循环模式。
- **会话持久化**：`<工作区>/history/<session>.md`、`<工作区>/plan/<session>.md`、`<工作区>/working_memory/<session>.md`；`ensure_workspace_dirs()` 在 `WORKSPACE_ROOT`（默认 `~/rivulet-workspace`，`RIVULET_WORKSPACE` 可覆盖）下创建 14 个数据目录并执行 home 共享目录同步（符号链接直通，失败回退复制镜像）；系统提示词中的 `{{WORKSPACE}}` 占位符在运行时替换为工作区绝对路径。
- **运行中交互**：`Agent.steer(text)` 入队，`AgentLoop.poll_steer` 在轮间 drain 注入；`Agent.request_interrupt()` 置位打断事件。
- **审批**：`tools.write/edit/cmd.approval: true` 时，`BeforeToolCallEvent` 经 `event_bus` 触发 `ask_user_handler` 弹窗确认，拒绝则 `event.cancelled = True`。

### 3.3 vision 工具与坐标协议 v2

`rivulet/vision/` 注册 17 个工具：`screenshot / view / click / move / drag / type_text / press_key / scroll / wait / list_windows / activate_window / set_window_frame / clipboard_read / clipboard_write / cursor_position / capture_state / verify_state`。

**双帧坐标协议**：

1. `screenshot` 把物理全尺寸 PNG 落盘到 `<工作区>/screenshots/`。
2. `view(path, region?)` 生成**模型帧**：全屏等比缩小或 `region` 裁剪放大到 `max_image_size`（默认 1280）宽，并记录 `phys_rect = [l,t,r,b]` 与帧尺寸 `fw×fh`。
3. `click/move/drag/scroll` 的 `x/y` 是**最近一次 view 的帧坐标**，`protocol.to_phys` 按
   `px = rect.l + fx × (rect.w / fw)`、`py = rect.t + fy × (rect.h / fh)` 换算并钳制到物理区域。
4. 动作后自动截图回填 `[IMAGE:path]` 标记；`AgentLoop._payload_messages` 在请求副本上把标记展开为 OpenAI `image_url`（data URI，JPEG，最长边 1280、质量 85），持久化历史仍是纯文本。
5. 动作工具加入 `serial_tool_names`，同一批多个 tool_calls 退化为顺序执行；动作间 `action_debounce`（120 ms）防抖；动作前在目标处显示高亮圆环；`confirmations: true` 时敏感键/超长输入走审批。

### 3.4 三种 CLI 前端

| 前端 | 命令 | 特点 |
| --- | --- | --- |
| Textual TUI（默认） | `rivulet` / `rivulet cli` / `rivulet "任务"` | 多面板、流式 Markdown、`/help /compact /copy /export /break /config /model /vision` 等命令、运行中 steer |
| 纯文本无头 | `rivulet cli --plain [任务]` | 不导入 Textual；token 流写 **stdout**，工具摘要写 **stderr**，可直接管道/重定向；无参数进入 `Rivulet>` REPL（`/reset` `/quit`） |
| 旧入口兼容 | `from rivulet.cli import main` | `cli.py` 保留 `main()`，旧脚本不受影响 |

`conf.py` 与 `factory.py` 的抽离使 `cli.py` 从 1098 行缩减到约 916 行，同时让 Stream / Desktop 复用同一套配置解析（`llm.mode` 选择 default/inner 区（兼容旧值 outer），`llm.model` 指向激活区模型代号，`_model_target_alias` 负责回退与校验）。

---

## 4. Stream CUA 模式技术原理

### 4.1 为什么用「流式行式 DSL」而不是 tool-calling

| 对比项 | tool-calling CUA（CLI 模式的做法） | Stream CUA（本模式） |
| --- | --- | --- |
| 一步的结构 | 模型输出完整 `tool_calls` JSON → 执行 → `role=tool` 结果 → 下一轮 | 模型输出纯文本动作行；**token 到换行符就执行**，不等整段回复结束 |
| 一次回复的动作数 | 通常 1 个（批量需要模型主动并行） | 可连续多行（如 `click` + `type` + `key enter`），行间按序立即执行 |
| 延迟来源 | 等待完整 JSON（含参数转义）生成完毕 | 只需等到第一个 `\n` |
| 上下文结构 | 每步插入 tool 协议消息，前缀易被打断 | 追加式：`assistant(动作原文)` + `user(观察文本 + 新截图)`，系统提示不变，利于 KV-cache 前缀复用 |
| 解析失败 | JSON 解析失败需重试 | 已知动词参数错误只跳过该行并发 `parse.error`，散文行静默忽略，不影响后续动作 |

### 4.2 动作 DSL 文法与增量解析

**文法（EBNF 近似）**：

```ebnf
program  = { line } ;
line     = [ "-" | "*" | "•" | ">" | digits "." ] , verb , args ;
verb     = "click" | "left_click" | "right_click" | "double_click" | "move" | "hover"
         | "drag" | "scroll" | "type" | "type_text" | "write"
         | "key" | "press" | "hotkey" | "wait" | "sleep"
         | "say" | "reply" | "tell" | "done" | "finish" | "task_done"
         | "screenshot" | "observe" | "look" ;
coords   = number , number ;
string   = '"' , { char | '\"' | '\\' | '\n' } , '"' | free_text ;
```

**规范动作与执行语义**（`actions.py` 解析 → `executor.py` 执行）：

| 输入行示例 | 规范动作 `name` | 参数 | 执行（`ActionExecutor`） | 是否 GUI（触发 settle） |
| --- | --- | --- | --- | --- |
| `click 320 240` / `right_click …` / `double_click …` | `click` | `x,y,button,clicks` | 帧→物理坐标，`act.click`（pyautogui） | ✓ |
| `move 100 200` | `move` | `x,y` | `act.move` | ✓ |
| `drag 10 20 300 400` | `drag` | `x1,y1,x2,y2` | 先 `act.move` 到起点再 `act.drag` 到终点 | ✓ |
| `scroll down 3 at 800 500` | `scroll` | `clicks(±N), x?, y?` | 可选先移鼠标，`act.scroll` | ✓ |
| `type "你好\n"` | `type` | `text` | `act.type_text`：ASCII 用 `write`，非 ASCII 走剪贴板 `Ctrl+V`（免疫输入法） | ✓ |
| `key ctrl+c` / `press enter` | `key` | `keys` | `act.press_key`（含 `+` 走 `hotkey`） | ✓ |
| `wait 0.5` | `wait` | `seconds`（钳制 0~30） | `time.sleep` | ✗ |
| `say "文本"` | `say` | `text` | 仅发 `say` 事件给用户 | ✗ |
| `done "摘要"` | `done` | `summary` | 标记声明完成，触发慢反思 | ✗ |
| `screenshot` | `screenshot` | — | 仅重新观察 | ✗ |

**增量解析算法（`LineActionParser`）**：

```text
buf ← ""
feed(delta):
    buf ← buf + delta
    while "\n" ∈ buf:
        line, buf ← buf.split("\n", 1)          # 行边界提交
        cmd ← parse_action_line(line)
        if cmd is invalid: errors.append(...)   # 不执行，发 parse.error
        elif cmd is not None: yield cmd         # 散文/围栏/空行 → None，忽略
    if len(buf) > 16384: 丢弃并记错             # 防模型跑飞吃内存
flush():                                         # LLM 流结束
    解析 buf 残余（模型最后一行常无换行）
```

- **行边界提交的防御意义**：若模型分片输出 `click 12` + `3 45` + `6`，在换行到达前不会把 `12` 当作完整 x 坐标执行；只有整行到齐才解析。
- **容错**：剥离 Markdown 粗体/反引号/列表前缀/代码围栏；引号串支持 `\" \\ \n \t` 反转义；流结束遇未闭合引号（截断）时去掉开头引号按自由文本处理；坐标支持小数并在换算时取整。
- **未知首词视为散文**（模型可能输出解释），只有「已知动词 + 非法参数」才记录 `parse.error`。

**坐标映射（`CoordMapper`）**：

```text
pixel 空间（默认）:   px = x × phys_w / frame_w      py = y × phys_h / frame_h
norm1000 空间:        px = x / 1000 × phys_w         py = y / 1000 × phys_h
钳制:                 px ∈ [0, phys_w − 1]           py ∈ [0, phys_h − 1]
```

其中 `frame_w×frame_h` 是模型实际看到的下采样帧尺寸，`phys_w×phys_h` 是抓屏物理尺寸。`norm1000` 与 Opensky 的 0..1000 归一化动作空间一致；`pixel` 与 MiniSkydive 默认的 `coord_space="pixel"` 一致。

### 4.3 屏幕帧管线与视觉差分

```text
ImageGrab.grab()  →  PIL RGB 物理全尺寸 (phys_w × phys_h)
   │  scale = min(1, max_edge / max(W, H))         # max_edge 默认 1280
   ▼  LANCZOS 重采样（只缩不放）
模型帧 (frame_w × frame_h) → JPEG(quality=60) → ScreenFrame.jpeg
   ├─ data_uri(): "data:image/jpeg;base64,…"       → 多模态 user 消息的 image_url
   ├─ save_frame(): <工作区>/screenshots/stream/<ts>_<seq>_<label>.jpg
   └─ visual_diff_ratio(prev, curr)
```

**视觉差分公式**（`screen.visual_diff_ratio`）：两帧各自转灰度并缩到 64×36 缩略图 `a、b`（2304 像素），

```text
D = (1/N) · Σ_i |a_i − b_i| / 255        ∈ [0, 1]
```

无上一帧或解码失败返回 `1.0`。缩略图平均绝对差只对整体亮度/布局变化敏感，对时钟秒数、光标闪烁这类小面积变化不敏感——正好适合「屏幕是否发生显著变化」的观察线程；单步动作前后的变化强度也会写入观察文本供模型参考。

`ScreenFrame` 字段：`jpeg, width, height, phys_width, phys_height, seq, ts, label, path, diff`，`meta()` 用于事件与 HTTP 状态输出。

### 4.4 快循环（Fast Action）

`StreamRuntime._run_task()` 的单步流程：

```mermaid
sequenceDiagram
    participant W as Worker 线程
    participant S as Screen
    participant L as StreamLLM（视觉模型）
    participant P as LineActionParser
    participant X as ActionExecutor
    W->>S: grab("initial") → frame₀
    W->>L: stream(system + user(任务 + frame₀))
    loop 每个 token（LLM 流式回调 on_token）
        L-->>W: delta
        W->>P: feed(delta)
        P-->>W: 完整动作行（换行提交）
        W->>X: execute(cmd, mapper(frame))
        X-->>W: {ok, action, detail, gui}
        W-->>W: emit action / action.result
    end
    W->>S: settle（若有 GUI 动作）→ grab("step{n}") → frame₁
    W->>W: diff = visual_diff_ratio(frame₀, frame₁)
    W->>L: 追加 assistant(动作原文) + user(观察文本 + frame₁)
    Note over W,L: 未触发反思 → 下一步；done / burst / 循环 → 慢反思
```

**消息结构（append-only）**：

```json
[
  {"role": "system", "content": "你是 Gpa Stream CUA 的「快思考执行器」…（静态）"},
  {"role": "user", "content": [
    {"type": "text", "text": "任务目标：…\n当前截图（模型帧）尺寸 1280x720 像素…"},
    {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,…"}}
  ]},
  {"role": "assistant", "content": "click 320 240\ntype \"hello Rivulet\"\nkey enter\n"},
  {"role": "user", "content": [
    {"type": "text", "text": "[第 1/24 步结果]\n- click(320,240) → 成功 物理(320,240)\n…\n屏幕变化强度 diff=0.042…"},
    {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,…"}}
  ]}
]
```

- 每步只做一次多模态流式调用；一次回复里的多行动作在流式回调中**同步**执行，天然保序。
- 只有 `gui=True` 的动作才等待 `settle_s`（默认 0.35 s）后抓帧；`say/done/wait` 不触发 settle。
- 动作签名（`ActionCommand.signature()`，忽略 `say/wait/screenshot`）按步汇总用于循环检测。
- `max_tokens`（默认 768）限制单步输出长度——动作行很短，防止模型在快循环里长篇大论。

### 4.5 慢循环（Slow Reflection）

**触发条件**（满足任一）：① 解析到 `done`；② 连续快跑步数 `burst ≥ fast_burst_steps`（默认 8）；③ 循环检测命中；④ 达到 `max_steps` 后的收尾（若还有反思轮数）。模型**没有任何动作、只输出文本**时直接视为最终答复，不进入反思。

**反思请求**：`system = REFLECT_SYSTEM_PROMPT`；`user = 任务目标 + 最近 40 条动作历史 + 执行器声明(done/摘要) + 已用步数 + 最新截图`。

**JSON 契约**：

```json
{"task_completed": true, "should_continue": false, "summary": "一句话结论", "next_instruction": ""}
```

**解析与决策**（`parse_reflect_json` 去代码围栏、截取首尾花括号；失败时以 `fallback_completed = 是否声明 done` 降级）：

| 反思结果 | 运行时行为 |
| --- | --- |
| `task_completed = true` | 任务结束，`status = "completed"`，`summary = decision.summary` |
| `task_completed = false` 且 `should_continue = true` 且步数未耗尽 | 追加一条 `[慢思考指示] 任务尚未完成：…。下一步：next_instruction` 的 user 消息，`burst` 归零、清空 done 声明，回到快循环 |
| `task_completed = false` 且 `should_continue = false` | 任务结束，`status = "incomplete"` |
| 反思调用失败 | 按执行器是否声明 `done` 降级判定，`should_continue = false` |

`reflect_max_rounds`（默认 2）限制单任务反思次数（含「继续」的轮次）；未启用反思（`reflect: false`）时：`done` 直接完成（摘要标注「未经慢思考验证」），循环命中直接停止，burst 到顶则继续快跑直到 `max_steps`。

**为什么快慢分离**：快模型（无思维链、低延迟）擅长「看一帧、动一下」，但容易在 `done` 上过度自信；慢模型带最新截图做一次严格验证，用少量额外调用换取任务真实完成率，同时通过 `next_instruction` 把纠偏意见喂回快循环。

### 4.6 循环检测

设每步的动作签名串为 `sᵢ`（该步所有非空签名的 `"|"` 拼接），只记录有签名的步。`_detect_cycle(sigs, max_period=3)` 在末尾寻找周期 `k ∈ {1,2,3}`：

```text
n ≥ 2k  且  sigs[n−k … n−1] == sigs[n−2k … n−k−1]   → 周期 k
```

命中即发 `cycle.detected` 事件，在观察文本末尾追加「疑似循环，请换思路」提示，并强制进入慢反思（未启用反思则直接 `incomplete` 收尾）。

### 4.7 观察线程与主动观察

`_watch_loop`（daemon 线程）每 `watch_interval_s`（默认 0.8 s）执行一次：

```text
while not shutdown:
    wait(interval)
    if busy: continue                    # 任务执行中不抢帧，避免干扰动作与事件
    frame = grab("watch", emit=False)    # 与上一帧做 visual_diff_ratio
    emit watch.frame(frame.meta())
    if frame.diff ≥ watch_diff_threshold and now ≥ cooldown:
        cooldown = now + max(1.0, 2×interval)
        emit watch.change(diff, seq)
        if proactive_watch and watch_goal and idle and queue empty:
            submit(watch_prompt(watch_goal, diff), source="watch")
```

`proactive_watch` 默认 `false`：只有用户显式设置 `watch_goal`（`Rivulet stream` 交互模式 `:watch 监控下载完成` 或 `POST /v1/watch`）并打开开关后，观察线程才会自动派发任务，避免「屏幕一动就乱点」。电子桌宠启动 Stream 后端时强制 `auto_watch=false`（待机不持续抓屏）。

### 4.8 状态机与事件流

```mermaid
stateDiagram-v2
    [*] --> idle
    idle --> queued: submit(task)
    queued --> observing: worker 取任务
    observing --> thinking: 初始帧 / 动作后新帧就绪
    thinking --> acting: 行边界解析出动作
    acting --> acting: 同一回复的下一行动作
    acting --> observing: 流结束 + settle
    thinking --> reflecting: done / burst 上限 / 循环命中 / 步数上限
    reflecting --> thinking: should_continue + next_instruction
    reflecting --> idle: completed / incomplete
    observing --> idle: stopped / error
    thinking --> idle: stopped / error
    idle --> [*]: close()
```

**事件结构**：`{"seq": int, "ts": float, "type": str, "data": {...}}`，经 `subscribe(cb)` 同步分发给所有订阅者（回调异常被吞掉，不影响运行时），环形缓冲最近 200 条供迟到订阅者回放。

| 事件 type | data 关键字段 | 触发时机 |
| --- | --- | --- |
| `state` | `state, task_id, step?, action?, label?` | 状态变化 |
| `task.queued` / `task.started` | `task_id, task, source` | 入队 / 开始执行 |
| `frame` | `seq, width, height, phys_width, phys_height, diff, path, label` | 任务帧抓取 |
| `watch.frame` / `watch.change` / `watch.error` | 帧元数据 / `diff, seq` / `error` | 观察线程 |
| `token` | `task_id, step, delta` | LLM 流式内容增量 |
| `action` / `action.result` | `name, raw, args` / `ok, action, detail, phys, gui` | 动作解析 / 执行结果 |
| `parse.error` | `line, error` | 已知动词参数非法 |
| `cycle.detected` | `period, step` | 循环检测命中 |
| `say` / `reflect` | `text` / `decision` | 对用户说话 / 慢思考结果 |
| `task.done` | `task_id, task, status, summary, steps, elapsed, error` | 任务结束（`completed / incomplete / stopped / error / max_steps`） |
| `task.error` / `task.dropped` / `stop.requested` | `error` / 被丢弃任务 / `reason` | 异常 / 取消时清空队列 / 请求停止 |

### 4.9 本地 HTTP + SSE 服务（`server.py`）

`Rivulet stream --serve`（默认只监听回环地址；`stream.server.host/port` 支持 `auto` 跟随系统——`host: auto` → `127.0.0.1`，`port: auto/0` → 由操作系统分配空闲端口，`auto_port: true` 时首选端口被占用会自动回退到系统空闲端口，实际地址以启动时打印的 `base_url` 为准）用标准库 `ThreadingHTTPServer`（`daemon_threads=True`）暴露：

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 内置实时看板（深色单页，`EventSource('/v1/events?replay=1')` 实时刷新日志与最新帧） |
| GET | `/v1/status` | `state, detail, busy, current, queue, model, tasks_done, last_result, latest_frame, watch_goal, config` |
| POST | `/v1/task` | `{"task": "...", "source": "api"}` → `{"ok": true, "task_id": "..."}`；缺 task 返回 400 |
| POST | `/v1/stop` | 停止当前任务并清空队列 |
| GET | `/v1/events?replay=1` | SSE 流：每条事件 `data: <json>\n\n`；`replay=1` 先回放最近 50 条；15 s 无事件发 `: ping` 心跳；客户端断开自动退订 |
| GET | `/v1/frames/latest` | 最新模型帧 JPEG（`image/jpeg`，`no-store`） |
| GET/POST | `/v1/config` | 读取/热更新 `proactive_watch, watch_diff_threshold, watch_interval_s, settle_s, max_steps, fast_burst_steps, reflect, watch_goal` |
| POST | `/v1/watch` | `{"goal": "监控下载完成"}` 设置观察目标 |
| GET | `/v1/health` | `{"ok": true}` |

**并发模型**：HTTP 请求线程只做参数解析与 `runtime.submit/cancel/update_config`；SSE 每个连接注册一个 `queue.Queue(maxsize=1000)` 订阅者，阻塞 `get(timeout=15)` 写事件，断开时在 `finally` 中退订；`handle_error` 静默连接类异常。运行时本身由独立 worker 线程串行消费任务队列，保证同一时刻只有一个任务在操作桌面。

### 4.10 中断与安全边界

- **停止**：`cancel()` 同时置位 `_cancel` 与 `_interrupt`、清空排队任务并发 `task.dropped`。`_interrupt` 传入 `LLMClient.chat_stream`，在每个 SSE 行边界检查；`_cancel` 在 token 回调、行解析、动作执行前、settle 前后、反思前后都会检查，任务以 `status="stopped"` 收尾。
- **动作白名单**：只有 DSL 表中的 12 类动作，模型无法让 Stream CUA 执行 shell、写文件或访问网络。
- **坐标钳制**：帧→物理换算后限制在屏幕范围内，非法数字行不执行。
- **干跑与离线**：`--dry-run` 使用真实模型但执行器换成 `DryRunExecutor`（只记录 `args` 与换算后的 `phys`）；`--mock` 进一步换成 `MockStreamLLM`（脚本化分块吐 token + 恒完成反思），整条链路零网络、零桌面副作用，用于演示与自测。
- **可选确认**：`Rivulet stream` 默认不弹确认；需要人工审批的敏感场景请用 CLI 模式（`tools.*.approval`）或 `vision.confirmations`。

---

## 5. 电子桌宠（旧版 Tk 实现存档，默认入口已切换为 Qt）

> **Organic Flow 更新（2026-12-25）**：以下 5.1–5.6 为旧 Tk `RobotPet` 实现存档说明，仅保留供兼容源码类参考。当前默认入口为 PySide6 Qt `AmbientWindow`（`rivulet.desktop.app:main`），`rivulet desktop`、`pet.main()` 与 `--legacy` 均统一进入 Qt，不再默认启动卡通角色；图标已替换为三层流体关键帧（见 5.7）。

### 5.1 窗口模型：无边框、置顶、色键透明

```python
root.overrideredirect(True)            # 去掉系统标题栏/边框
root.attributes("-topmost", True)      # 始终置顶
root.configure(bg="#ff00fe")           # 洋红作为透明色键
root.wm_attributes("-transparentcolor", "#ff00fe")   # Windows 分层窗口：该颜色像素完全透明
canvas = tk.Canvas(root, bg="#ff00fe", highlightthickness=0, bd=0)
```

- 机器人本体用不透明颜色绘制，因此透明区域可「透出」桌面，而机器人像素仍正常接收鼠标事件。
- 非 Windows 平台没有 `-transparentcolor` 时自动回退为浅蓝纯色背景（`transparent_ok=False`），功能不受影响。
- 窗口尺寸 `148×164`，位置保存在 `rivulet/desktop/state.json`（`x, y, mode`），默认在屏幕右下角；每次启动钳制在屏幕内。
- Tk 使用逻辑像素（本机 1280×853），而抓屏/pyautogui 使用物理像素（3840×2560）。机器人内部的位置、拖动、气泡定位全部在 Tk 逻辑坐标中自洽；Stream CUA 的坐标换算只依赖截图帧与物理尺寸，不依赖 Tk 坐标，两者互不干扰。

### 5.2 矢量绘制（`RobotPet._build_robot`）

全部用 Canvas 图元绘制，不依赖图片；Tk 没有原生圆角矩形，`_rr_points()` 生成 12 个控制点，`create_polygon(..., smooth=True)` 用样条近似圆角。

| 部件 | 图元 | 几何（画布坐标） | 颜色 | 标签 |
| --- | --- | --- | --- | --- |
| 地面阴影 | oval | (34,146)-(114,158) | `#dbe6f8` | `robot, shadow` |
| 脚 ×2 | 圆角多边形 | (46,132)-(64,148)、(84,132)-(102,148) | `#cfe0ff` / 描边 `#7ea6ff` | `robot` |
| 身体 / 肚皮 / 爱心 | 圆角多边形 + text `♥` | (38,90)-(110,140) / (54,100)-(94,132) | `#eef5ff` / `#fff` / `#ff6b9d` | `robot` |
| 手臂 ×2 | 圆角多边形 | (22,98)-(40,116)、(108,98)-(126,116) | `#cfe0ff` | `robot, arm_l/arm_r` |
| 耳朵 ×2 | oval | (23,62)-(33,72)、(115,62)-(125,72) | `#ffd166` | `robot` |
| 天线杆 + 灯泡 + 高光 | line + oval ×2 | (74,38)→(74,24)，(66,8)-(82,24) | `#7ea6ff` / `#ffd166` | `robot, bulb` |
| 头 / 面罩 | 圆角多边形 | (30,38)-(118,98) / (42,50)-(106,88) | `#eef5ff` / `#1e2a4a` | `robot` |
| 眼睛 + 高光 | oval ×4 | (51,58)-(65,76)、(83,58)-(97,76) 等 | `#5ff0ff` / `#fff` | `robot, eye, eye_hi` |
| 开心眼 `^ ^` | arc ×2（初始 hidden） | (51,60)-(65,74)、(83,60)-(97,74) | `#5ff0ff` | `robot, happy` |
| 腮红 / 嘴 | oval ×2 + arc | (42,74)-(50,80)、(98,74)-(106,80)；嘴 (67,72)-(81,82) | `#ff9ec4` / `#5ff0ff` | `robot` |
| 星星 ×2 | text `✦`（初始 hidden） | (16,34)、(131,24) | `#ffd166` | `robot, sparkle` |
| 状态灯 | oval | (100,128)-(110,138) | 动态 | `robot, dot` |

所有部件带 `robot` 标签，浮动时统一 `canvas.move("robot", 0, dy)`；眼睛/高光不靠 move，而是每帧由 `_update_eyes()` 按「基础坐标 + 眼神偏移 (+ 眨眼压扁)」直接写 `coords`，避免累积漂移。

### 5.3 动画状态机（50 ms 时钟）

`_mood ∈ {idle, thinking, acting, reflecting, happy, error}`，`_tick()` 每 50 ms 执行一次（`after(50, …)`，退出时 `after_cancel`）：

| 动画 | 公式 / 规则 | 说明 |
| --- | --- | --- |
| 浮动 | `dy = A·sin(ωt)`，工作态 `A=4.5, ω=3.4`，空闲 `A=2.8, ω=1.7`；`happy` 时再减 `|sin(6t)|·5` | 拖动时 `dy=0`；只移动增量 `dy − applied_dy` |
| 眨眼 | 每 2.4~4.8 s 随机触发，持续 0.13 s，眼睛高度压到 ±1.2 px，高光隐藏 | `happy` 态不眨眼 |
| 眼神 | 思考：`(2.2·sin(3t), −1.8)`；执行：`(0, 0.6)`；拖动：`(dx/20, dy/20)` 限幅 ±3/±2；其余 `(0,0)` | 让机器人「看向」动作方向 |
| 开心眼 | `happy` 时隐藏椭圆眼/高光/嘴，显示 `^ ^` 弧线 | 任务成功 2.4 s |
| 天线脉冲 | 工作态 `int(t×4) % 2 == 0` 时灯泡在 `#ff8a5b`/`#ffd166` 间交替 | 表示正在处理 |
| 挥手 | 右臂 `y` 偏移 `sin(7t)·4` | 仅工作态 |
| 星星 | 工作 / 悬停 / 开心时显示，其余隐藏 | |
| 状态灯 | 空闲绿 `#4ade80`、工作橙 `#fbbf24`、开心蓝 `#60a5fa`、出错红 `#f87171` | 一眼看出状态 |

`happy/error` 在 `_mood_until` 到期后自动回到 `idle`。

### 5.4 交互与气泡

**鼠标**：

- `<ButtonPress-1>` 记录 `(x_root, y_root, 窗口 x, 窗口 y)`；`<B1-Motion>` 位移 > 3 px 判定为拖动，窗口跟随并限制在屏幕内，气泡同步 `position()`；`<ButtonRelease-1>` 时若发生过拖动则保存位置，否则视为点击。
- 点击：无气泡/气泡已销毁 → 若空闲则打开**输入气泡**，若在运行则打开运行气泡；已是输入气泡 → 关闭；其他 → 置顶。
- 右键：弹出 `tk.Menu` —— 派发新任务、模式单选（自动判断 / CLI / Stream CUA）、停止当前任务、隐藏气泡、退出。模式切换写回 `state.json`。

**气泡（`TaskBubble`）**：独立 `Toplevel`，同样无边框/置顶/色键透明；Canvas 上画圆角卡片（`_rr`）+ 底部三角小尾巴指向机器人，再用 `create_window` 嵌入白色 `Frame` 承载真实控件。三种形态：

| 形态 | 高度 | 内容 |
| --- | --- | --- |
| 输入 `show_input` | 178 | 标题、`Entry`（Enter 提交，Esc 关闭）、模式 chips（自动/CLI/Stream）、`出发 ✨` 按钮、提示 |
| 运行 `show_running` | 176 | 标题 + `[CLI]` / `[Stream CUA]` 徽标、任务名、实时行（token 尾部 / `▶ 动作` / `💬 say` / `🧠 慢思考`）、细节行（步骤/工具/结果）、`⏹ 停止`、`收起` |
| 完成 `show_done` | 170 | `🎉 搞定啦！` 或 `😵 …`、摘要（最多 150 字）、元信息（模式/步数/耗时）、`再来一个 ✨` |

定位：`x = 机器人中心 − 气泡宽/2`，`y = 机器人顶 − 气泡高 + 8`，左右/上下钳制在屏幕内；上方放不下时翻到机器人下方。气泡随机器人拖动实时重定位。

### 5.5 线程模型与事件泵

Tk 不是线程安全的，因此严格遵循「**只有主线程碰 Tk**」：

```mermaid
flowchart LR
    subgraph 主线程["Tk 主线程"]
        T["_tick() 50ms 动画"] --- P["_poll() 40ms 消费队列"]
        P --> H["_handle(): 更新气泡 / _mood / 动画"]
    end
    subgraph 工作线程
        C["CLI worker: build_agent(quiet) → agent.run()"] --> Q["queue.Queue"]
        S["Stream worker: runtime.subscribe → submit"] --> Q
    end
    Q --> P
```

- **CLI worker**：`build_agent(quiet=True)` 构建 Agent，覆盖 `agent.on_token / agent.loop.on_token`（节流 0.12 s 把最近 240 字以 `("live", text)` 入队）与 `agent.tools.on_tool_call`（`("detail", "🔧 name(args)")`）；结束后入队 `("done", {ok,title,summary,meta})`。停止按钮调用 `agent.request_interrupt()`。
- **Stream worker**：懒加载 `StreamRuntime`（`auto_watch=false`，可 `dry_run`），`subscribe(lambda ev: q.put(("stream", ev)))` 后 `submit(task)`。主线程 `_handle_stream` 把运行时事件映射为气泡/动画：

| 运行时事件 | 气泡 / 机器人反应 |
| --- | --- |
| `state: thinking/observing` | `_mood=thinking`，眼神张望，细节行「👀 观察屏幕…」 |
| `state: acting` | `_mood=acting`，实时行 `▶ 动作原文` |
| `token` | 累积尾部 120 字实时显示（0.12 s 节流） |
| `action` / `action.result` | 实时行动作、细节行 `↳ ✓/✗ action detail` |
| `say` / `reflect` | 实时行 `💬 …` / `🧠 摘要` |
| `task.done` | 取消订阅；`completed` → `happy` 动画 + 完成卡片；其余按状态显示；`stopped` → 「已停止」 |

- 完成后 `_append_history` 把 `{ts, task, backend, ok, summary, meta}` 追加到 `rivulet/desktop/history.jsonl`。
- `_poll()` 每次最多消费 100 条队列事件，避免事件爆发卡住 UI。

### 5.6 工作台与普通对话的工具

电脑操作工作台统一使用桌面视觉执行器。包含网址或浏览器关键词的任务仍由智能体观察屏幕、操作鼠标键盘。普通对话的浏览器工具默认关闭，可在对话窗口的「工具」中配置浏览器和允许的网站。浏览器工具使用 Playwright，需要安装对应运行时。桌面任务授权的范围、限制及重启方式见 [统一 CUA 使用说明](docs/UNIFIED_CUA.md)。

### 5.7 图标与桌面快捷方式

- **图标**（`desktop/icon.py`）：由流体几何模型绘制待命 `t=0.65s` 静态关键帧（4× 超采样、透明背景、三条细轮廓 alpha 0.80/0.50/0.25、内层同色径向填充 0.14→0.10），生成 `rivulet.png` 与七尺寸 `rivulet.ico`（256/128/64/48/32/24/16，每个尺寸独立绘制，16px 使用简化双轮廓 1px 描边）。旧文件名 `robot.ico` / `robot.png` 作为兼容别名同步更新为相同流体内容；`render_robot()` 保留为兼容函数名但返回流体图标。
- **快捷方式**（`desktop/shortcut.py`）：通过系统脚本宿主在桌面创建 `Rivulet.lnk`：目标 `pythonw.exe`（无控制台窗口）、参数 `-m rivulet desktop`、工作目录为工作区目录（默认 `~/rivulet-workspace`）、图标 `rivulet.ico`。桌面路径优先用系统桌面路径解析（兼容 OneDrive 重定向）。
- **pythonw 防护**：`pythonw` 下 `sys.stdout/stderr` 为 `None`，`pet.main()` 先把它们重定向到 `os.devnull`，避免 `print` 抛异常。

---

## 6. 配置参考

### 6.1 配置分层与路径

| 优先级 | 来源 | 位置 / 说明 |
| --- | --- | --- |
| 1（最高） | 环境变量 | `RIVULET_API_KEY` / `RIVULET_BASE_URL` / `RIVULET_MODEL`（兼容 `OPENAI_API_KEY` / `OPENAI_BASE_URL` / `OPENAI_MODEL`）；任一设置即生效：强制 `default` 区、模型代号 `env`，未设置的字段沿用当前激活模型 |
| 2 | 显式路径 | `RIVULET_CONFIG=/path/to/config.yaml`（或调用方传入 `path`） |
| 3 | 用户配置目录 | Windows `%APPDATA%\rivulet\config.yaml`；macOS `~/Library/Application Support/rivulet/config.yaml`；Linux `$XDG_CONFIG_HOME/rivulet/config.yaml` 或 `~/.config/rivulet/config.yaml`。首次运行自动从包内 `config.example.yaml` 播种；非 Windows 平台写入后尝试设为 0600 |
| 4 | 开发检出回退 | `rivulet/config.yaml`（包目录内，已被 `.gitignore` 排除，仅开发时可选） |
| 5 | 包内模板 | `rivulet/config.example.yaml`：只读模板，`api_key` 为空，不含任何真实密钥 |

**工作区与包目录解耦**：运行时数据（`plan / history / memory / working_memory / goals / knowledge / skill / input / tmp / output / screenshots / desktop` 等）默认落在 `~/rivulet-workspace/`，`RIVULET_WORKSPACE` 可覆盖。pip 安装后包目录（`site-packages/rivulet/`）只读、升级会被覆盖，因此配置与数据都不写在包目录内。

**环境变量解析顺序**（`conf.env_overrides`）：`RIVULET_*` 优先于 `OPENAI_*`；`conf.apply_env_overrides(cfg)` 返回新 dict（不修改入参），把结果写入 `llm.models.env` 并设置 `llm.mode=default`、`llm.model=env`，所以 `build_llm`、`build_agent`、`active_model_info`、Stream CUA 与电子桌宠全部自动生效。

### 6.2 子命令

```bash
rivulet init [--provider deepseek|openai|mimo|custom] [--api-key K] [--base-url URL] \
             [--model NAME] [--alias ALIAS] [--config PATH] [--non-interactive]
rivulet doctor [--ping] [--timeout 15] [--json]
rivulet config path
rivulet config show [--json]        # 密钥字段脱敏为 ***
rivulet config get <key>            # 点号路径；密钥类字段输出 ***
rivulet config set <key> <value>    # 点号路径，不存在自动新增；写回当前生效配置文件
```

- `init`：交互式时逐项询问服务商 / Base URL / 模型名 / 代号 / API Key（`getpass` 不回显），或非交互按参数写入；保留已有模型条目，只更新目标 alias，并把 `llm.mode` 设为 `default`、`llm.model` 设为该 alias；输出中 Key 脱敏。
- `doctor`：检查 Python 版本、配置来源、激活模型（Key 脱敏）、环境变量覆盖、工作区可写性（写探针文件后删除）、核心 / CLI / vision / 桌面依赖；`--ping` 额外以 `timeout` 秒、单次重试向当前端点发一条最小请求。存在 `fail` 项时退出码 1。
- `config set` 与 TUI 内 `/config set` 共用 `conf._config_set`，写回同一份用户配置（`conf.config_path()`）。

### 6.3 配置字段（`config.example.yaml`）

模板含 `llm / home_path / agent / tools / vision / stream / desktop` 各段；`llm-inner` 为可选内部网关区（默认注释掉）。`stream` 与 `desktop` 两段：

```yaml
stream:
  max_edge: 1280              # 模型帧长边像素
  jpeg_quality: 60            # 模型帧 JPEG 质量
  max_steps: 24               # 单任务最大快循环步数
  fast_burst_steps: 8         # 连续快跑步数上限 → 触发慢反思
  reflect: true               # 是否启用慢思考验证
  reflect_max_rounds: 2       # 单任务最多反思轮数
  settle_s: 0.35              # GUI 动作后等待界面稳定再抓帧
  action_delay_s: 0.12        # 动作间最小间隔（防抖）
  coord_space: pixel          # pixel | norm1000
  max_tokens: 768             # 快循环单次输出上限
  watch_interval_s: 0.8       # 观察线程采样间隔
  watch_diff_threshold: 0.03  # 触发 watch.change 的视觉差分阈值
  proactive_watch: false      # 观察线程是否自动提交任务（需设置 watch_goal）
  save_frames: true           # 帧是否落盘到 <工作区>/screenshots/stream/
  frames_dir: ""              # 自定义帧目录
  overlay_ring: true          # 动作前光标高亮圈（Windows）
  dry_run: false              # 只记录不执行
  mock: false                 # MockStreamLLM + DryRun
  auto_watch: true            # 是否启动观察线程
  server:/n    host: "auto"              # auto/localhost/127.0.0.1（回环，跨机器通用）
    port: "auto"              # auto/0=跟随系统分配空闲端口；或固定端口如 8790
    auto_port: true           # 首选端口被占用时自动改用系统空闲端口（--port 显式指定时不回退）

desktop:
  scale: 1.0                  # 桌宠尺寸倍率 1.0~2.0（高 DPI / 嫌小时调大）
  mode: "auto"                # auto | cli | stream（命令行 --backend 优先）
  dry_run: false
```

> **高 DPI 与桌宠尺寸**：`desktop.scale` 是在系统 DPI 之外再叠加的用户倍率，实际窗口尺寸 = 设计尺寸（桌宠 148×164、气泡 340 宽）× 系统 DPI 倍率 × `desktop.scale`。桌宠进程在创建任何 Tk 窗口前调用 `_enable_dpi_awareness()` 声明 Per-Monitor DPI 感知，再按 `winfo_fpixels('1i')/96` 等比放大全部画布图元、线宽与内边距；字号用磅值，由 Tk 按 `tk scaling` 自动放大。
>
> 为什么必须启动即声明：`pyautogui` 依赖的 `pyscreeze` 在 import 时会调用 `SetProcessDPIAware()`。若桌宠以「DPI 不感知」启动，Windows 会把 148×164 的窗口按系统缩放位图拉伸（例如 300% 下显示为 444×492，且发虚）；首次派发任务、worker 线程 import `pyautogui` 后，整个进程被切成 DPI 感知，已存在的窗口立刻按 1:1 物理像素重绘——桌宠与气泡会瞬间缩小到 1/2、1/3，这就是「输入内容后机器人变小」。启动即感知后，import 前后窗口物理尺寸一致（回归测试 `test_size_stable_after_pyautogui_import`），画面也更清晰；`_assert_geometry` 仍保留为每 0.5s 的兜底自检。若想让桌宠更大，用 `rivulet config set desktop.scale 1.5`。

**Stream CUA 使用的模型**：`conf.active_model_info` 解析出的当前激活模型（`llm.mode` 为 `inner` 时取 `llm-inner.models[...]`，否则取 `llm.models[...]`；环境变量覆盖时为 `default/env`）。该模型**必须支持视觉输入**（OpenAI 兼容 `image_url` data URI 多模态格式）。切换模型：`rivulet config set llm.model <alias>`，或 `rivulet config set llm.models.<alias>.api_key <key>`。

---

## 7. 快速开始

### 7.1 安装

```bash
# 从 PyPI（发布后）
pipx install "rivulet-agent[all]"          # 推荐：独立环境，命令行直接可用
# 或从 GitHub / 源码
pip install "git+https://github.com/<owner>/rivulet.git"
git clone https://github.com/<owner>/rivulet && cd rivulet && pip install -e ".[all]"
```

- Python 3.10+（在 3.13 上验证）。
- 核心依赖：`pyyaml requests pillow rich textual`；`[vision]` / `[all]` 追加 `pyautogui pyperclip`（真实桌面动作与 17 个 vision 工具）；电子桌宠使用标准库 `tkinter`（Linux 需系统包 `python3-tk`）。
- 无需 Web 框架：HTTP/SSE 服务与 SSE 客户端解析均为标准库实现。

### 7.2 首次配置

```bash
rivulet init                # 交互式：选服务商 → 填 Base URL / 模型 / API Key（写入用户配置目录）
# 或纯环境变量（不落盘，优先级最高）：
export RIVULET_API_KEY=sk-xxx
export RIVULET_BASE_URL=https://api.deepseek.com
export RIVULET_MODEL=deepseek-chat
rivulet doctor --ping       # 自检并测试连通性
```

Windows 上从快捷方式启动的电子桌宠**不继承**终端里的临时 `export`；请用 `rivulet init` 写入用户配置，或用 `setx RIVULET_API_KEY sk-xxx` 写用户级环境变量。

#### 用 Windows cmd 设置 API 与推理参数

在 `cmd.exe` 里（不是 PowerShell / git-bash）有两种写法，推荐第 1 种（写入用户配置，永久生效、桌宠也能读到）：

**方式 A：`rivulet init` / `rivulet config set`（写入 `%APPDATA%\rivulet\config.yaml`）**

```bat
:: 1) 一次性写入 API Key / Base URL / 模型（非交互，适合 cmd）
rivulet init --provider deepseek --api-key sk-你的密钥 --non-interactive

:: 或者交互式（Key 不回显）
rivulet init

:: 2) 用 config set 改任意 API / 推理参数（点号路径，自动转类型）
rivulet config set llm.models.deepseek.api_key sk-你的密钥
rivulet config set llm.models.deepseek.base_url https://api.deepseek.com
rivulet config set llm.models.deepseek.model deepseek-chat
rivulet config set llm.models.deepseek.temperature 0.3
rivulet config set llm.models.deepseek.max_retries 5
rivulet config set llm.models.deepseek.timeout 120.0

:: 3) Agent / 工具 / Stream CUA 推理设置
rivulet config set agent.max_turns 60          :: CLI 最大轮次
rivulet config set agent.compact_ratio 0.8     :: 上下文压缩阈值
rivulet config set tools.cmd.approval true     :: 执行命令前需确认
rivulet config set vision.enabled true         :: 启动时注册 17 个桌面视觉工具
rivulet config set stream.max_tokens 1024      :: 快循环单次输出上限
rivulet config set stream.reflect true         :: 慢思考反思开关
rivulet config set stream.max_steps 24         :: 单任务最大快循环步数

:: 4) 核对与自检
rivulet config path
rivulet config show                            :: 密钥自动脱敏为 ***
rivulet config get llm.models.deepseek.temperature
rivulet doctor --ping                          :: 测试模型连通性
```

**方式 B：环境变量（临时会话用 `set`，永久写用户级用 `setx`）**

```bat
:: 仅当前 cmd 窗口生效
set RIVULET_API_KEY=sk-你的密钥
set RIVULET_BASE_URL=https://api.deepseek.com
set RIVULET_MODEL=deepseek-chat

:: 写入用户级环境变量（新开的窗口 / 桌宠可见，需重开 cmd）
setx RIVULET_API_KEY "sk-你的密钥"
setx RIVULET_BASE_URL "https://api.deepseek.com"
setx RIVULET_MODEL "deepseek-chat"
```

优先级：`RIVULET_*` 环境变量 > `RIVULET_CONFIG` 指定的文件 > 用户配置 > 包内模板。设置任一环境变量即强制走 `default/env` 模型；`config set` 修改的是用户配置文件，两者可叠加（环境变量覆盖同名字段）。

### 7.3 三种形态

```bash
# ── CLI 模式 ─────────────────────────────────────────────
rivulet                                          # Textual TUI（兼容旧用法）
rivulet "把 input/销售数据.xlsx 汇总成 output/报告.docx"   # TUI 单次任务（兼容旧用法）
rivulet cli                                      # 显式 CLI TUI
rivulet cli --plain "解释 rivulet/core.py 的 AgentLoop" > answer.md   # 纯文本，可管道
rivulet cli --plain                              # rivulet> 交互

# ── Stream CUA 模式 ──────────────────────────────────────
rivulet stream "打开记事本，输入 hello world 并保存"
rivulet stream --dry-run "点击屏幕中央"           # 真实模型，动作只记录
rivulet stream --mock --no-watch "演示任务"       # 离线 Mock + DryRun 全链路
rivulet stream --serve --port 8790               # 本地 HTTP/SSE 服务 + 看板 + cua> 交互
rivulet stream --serve --no-repl                 # 只跑服务
# 另开终端给服务下任务：
curl -s -X POST http://127.0.0.1:8790/v1/task -H "Content-Type: application/json" \
     -d '{"task": "打开浏览器搜索 rivulet"}'
curl -s http://127.0.0.1:8790/v1/status
curl -N "http://127.0.0.1:8790/v1/events?replay=1"     # SSE 实时事件流
# 浏览器打开 http://127.0.0.1:8790/ 查看看板与最新屏幕帧

# ── Organic Flow 桌面角色（默认 Qt）──────────────────
rivulet desktop                                  # 启动 Qt AmbientWindow（连接/拉起本地 daemon）
rivulet desktop --install-shortcut               # 在桌面创建「Rivulet」快捷方式
rivulet-desktop                                  # 安装后的 GUI 入口（无控制台窗口，直接启动 Qt app.main）
```

角色用法：**默认 56×56 独立流体角色**；鼠标**悬停 160ms** 展开为 144×56 胶囊（离开 400ms 收拢），**左键单击**打开/关闭 QuickCommand 快捷输入框，**按住拖动**超过系统阈值移动位置（拖动不触发命令框），**Enter/Space** 打开命令框、**Esc** 关闭，**右键**菜单（打开工作台 / 观察开关 / 设置 / 退出）。

---

## 8. 测试与验证

```bash
cd C:/agents/rivulet
python -m unittest discover -s tests -t . -v
# Ran 56 tests ... OK
```

| 测试文件 | 覆盖内容 |
| --- | --- |
| `tests/test_stream.py`（25 项） | DSL 全动作解析、引号/转义/自由文本、格式化容错、非法动词、**行边界截断防线**、flush 未换行/未闭合引号、超长缓冲保护；`CoordMapper` pixel/norm1000 与钳制；帧缩放/不放大/data URI；视觉差分（同图 0、异图 >0.5）；反思 JSON 容错解析；Mock 运行时全链路（事件序列、坐标换算、say/done）；**反思先继续后完成**；反思判未完成停止；循环检测；关闭反思；**流中取消**；坏行动作不执行；观察线程 `watch.frame`/`watch.change`；热配置；HTTP 服务（status/看板/task 生命周期/SSE 回放/最新帧/config/stop/400） |
| `tests/test_modes.py`（10 项） | 入口参数解析（cli/stream/desktop，`--backend`/`--mode`）；配置段与类型钳制；`factory.build_agent(quiet=True)` 静默且注册 17 个 vision 工具；`--plain` 流式 stdout / 工具摘要 stderr；终端事件打印机；图标生成（ICO/PNG 256 RGBA）；桌面目录；**Tk 机器人**：关键词路由、点击开气泡、拖动改位置、再点关闭、假后端派发→运行→完成卡片→`history.jsonl` |
| `tests/test_config.py`（21 项） | 用户配置目录布局；配置路径优先级（显式 > `RIVULET_CONFIG` > 用户目录）；首次运行从模板播种且不覆盖已有文件；`env-missing` 回退模板；`_config_set/_config_get` 往返；环境变量覆盖（`RIVULET_*` 优先于 `OPENAI_*`、部分覆盖继承当前模型、强制 default 覆盖 inner、入参不被修改、脱敏）；`init` 非交互写入与多别名保留；`doctor` 在环境变量下的通过/缺 Key 失败；`config path/show/get/set` 经 `entry.main` 全链路；新子命令参数解析；`{{WORKSPACE}}` 占位符替换 |

全部测试隔离在临时目录（`tempfile` + 环境变量 patch），不读写真实用户配置。此外可用 `rivulet stream --mock --no-watch --no-save "演示任务"` 观察完整事件流（点击/输入/回车 → say → done → 慢思考 → `[completed]`）。

---

## 9. 已知边界与设计取舍

1. **模型能力依赖**：Stream CUA 需要支持 `image_url` 的多模态模型；模型不遵循 DSL（输出长散文）时会频繁触发 `parse.error` 或 `max_steps`，可通过 `coord_space`、`max_tokens`、提示词与换更强模型缓解。
2. **单主屏**：抓屏使用 `PIL.ImageGrab.grab()` 主屏范围，多屏扩展区域不在模型帧内；坐标换算以主屏物理尺寸为准。
3. **DPI 缩放**：桌宠进程启动即声明 Per-Monitor DPI 感知，Tk 图元按「系统 DPI × `desktop.scale`」等比放大、字号按磅值由 Tk 自动放大，因此桌宠/气泡与 Stream CUA 的物理像素坐标（截图、pyautogui）处在同一坐标系，不会再出现 `pyautogui` 被 import 后窗口缩小的现象；`desktop.scale` 只是用户额外倍率，不影响坐标语义。
4. **延迟与上下文**：每步都会追加一张 JPEG 模型帧到对话，`max_steps` 越大上下文图像 token 越多；`max_steps: 24`、`jpeg_quality: 60` 是延迟/成本的折中。
5. **慢反思是额外调用**：`done`/burst/循环/步数上限各可能触发一次反思，可用 `--no-reflect` 或 `reflect: false` 关闭（以牺牲完成率为代价）。
6. **Stream CUA 不做 shell**：这是安全边界而非缺陷；需要命令行/文件能力时用 CLI 模式，机器人自动路由也会把这类任务交给 CLI Agent。
7. **机器人点击**：Windows 上依赖 `-transparentcolor` 分层窗口，透明区域鼠标穿透、机器人本体可点击；非 Windows 平台回退为纯色背景。
8. **服务为单进程本地服务**：默认只绑定 `127.0.0.1`；多客户端共享同一任务队列（串行执行）；SSE 订阅者队列满时丢弃事件（`maxsize=1000`）。
9. **配置与密钥**：仓库内不含任何真实密钥——`config.yaml` 已在 `.gitignore` 中，模板 `config.example.yaml` 的 `api_key` 为空，`oaf/config.yaml` 同样被忽略（仅保留 `oaf/config.example.yaml`）。本地配置在用户配置目录（见 §6.1），环境变量可覆盖；旧版 `llm-inner` 内网网关仅作为可选配置保留，默认模板已移除。
10. **PyPI 名称**：`rivulet` 已被无关项目占用，发行名为 `rivulet-agent`；`pip install rivulet-agent` 后命令行与导入名均为 `rivulet`。
11. **尚未声明 License**：发布前需补充 `LICENSE` 文件。
12. **多 CUA 并行**：当前 Stream CUA 是单运行时、单任务队列串行执行，共享同一套键鼠与主屏，**不支持同一桌面上的多 CUA 并行**；同时启动多个实例会争用输入焦点。多 CUA 需要隔离环境（多显示器 / 多虚拟机 / 多容器）与调度层，详见 `docs/PERSISTENT_REALTIME_GAP.md`。

---

## 9.5 Organic Flow 桌面界面（PySide6，默认桌面入口）

Qt 桌面入口为当前默认桌面角色入口（`desktop.qt` 默认 true，PySide6 缺失时明确报错并提示安装，不回落卡通角色）：

```bash
pip install -e ".[desktop]"            # 安装桌面依赖 PySide6（LGPLv3 / 商业许可）
rivulet desktop                        # 启动对话窗口与 Qt AmbientWindow
rivulet desktop --legacy               # 兼容旧参数：打印废弃提示并转发到 Qt，不回退卡通角色
# 若显式设置 RIVULET_DESKTOP_QT=0 或 --legacy，同样转发到 Qt（卡通入口已废弃）
```

对话窗口支持按项目整理会话、项目内搜索标题和消息、移动对话，以及在每段对话中选择模型。顶部「模型」可编辑 default 或 inner 配置；环境变量模型只读，保存时检查文件冲突并原子替换。消息、模型快照和请求状态保存在工作区的 `desktop/chat.sqlite3`；旧库首次升级前会生成本地备份。生成中可停止，失败可重试最后一轮，成功的最后一轮可重新生成。重试复用原用户消息；失败、取消或中断的回复不会进入后续模型上下文。关闭对话窗口仅隐藏窗口；退出应用时等待模型工作线程停止。助手消息使用本地 Markdown 渲染（支持粗体、斜体、粗斜体、行内代码、有序/无序列表与代码块），代码块可复制，外部链接只有点击后才会打开，且仅放行无凭据的 `http`/`https` 地址；畸形链接（如非法 IPv6、越界端口）会降级为转义原文而不会导致视图崩溃。长代码与长段落消息由外层列表统一纵向滚动，不叠加内嵌滚动条，并缓存已加载会话的视图以加速来回切换。模型 inner 配置保存时统一使用 `api-key` 字段：留空保留旧密钥（含旧 `api_key` 字段自动归一），勾选清除会同时清除 `api-key` 与遗留 `api_key`。普通聊天默认不提供工具，模型请求经 `EgressGuard` 检查。可在「工具」中启用浏览器并配置允许的网站，网页内容可能发送给所选模型。左侧「电脑操作任务」统一使用桌面视觉与鼠标键盘，授权由 daemon 管理。详见 [统一 CUA 使用说明](docs/UNIFIED_CUA.md)。

- **组成**：`theme.py`（深色/浅色 Token 与 QSS，Primary hover 保持绿色色系）、`orb.py`（`geometry_at` 纯函数几何 + 单调时钟相位积分 + 280ms smoothstep 插值 + 审批 450ms 脉冲 + 完成 800ms 扩散 + 错误冻结停 timer + 减少动态静态关键帧）、`windows/ambient.py`（默认 Collapsed 56×56 独立角色，悬停展开 144×56 胶囊，Collapsed/HoverPending/Expanding/Expanded/CollapsePending/Collapsing 状态机，位置持久化只存稳定锚点）、`widgets/command_bar.py`（QuickCommand 560 DIP 宽、输入最小高 88 DIP）、`widgets/attachment_composer.py` + `attachments.py`（拖拽/多选附件、类型白名单、SHA256 去重、提交前重校验与受限暂存快照）、`windows/workspace.py` + `widgets/timeline.py`（980×680 任务工作台、token 45ms 合并刷新）、`windows/settings.py` + `windows/approval.py`（控制中心与审批弹窗）、`platform/`（全局热键、截图覆盖层排除、托盘）。
- **架构**：UI 不持有模型客户端、不执行工具；`controller.py` 把意图转为任务命令、把运行时事件转为不可变 `ViewEvent`；`event_bridge.py` 经 queued Signal 把后台事件投递到 Qt 主线程；`composition.py` 用静态依赖图 + 作用域 + 任务级版本快照装配内核（见 `docs/V2_DELIVERY.md`）。
- **验证与报告**：`pytest 123 passed (+8 subtests)`、零 API 请求 0 次；视觉验收截图、安全整改报告与性能实测见 `docs/V2_DELIVERY.md` 与 `docs/V2_SECURITY.md`。

---

## 10. 文件清单

| 文件 | 行数量级 | 职责 |
| --- | --- | --- |
| `pyproject.toml` | ~60 | 打包配置：依赖、extras、`rivulet` / `rivulet-desktop` 入口、包数据 |
| `rivulet/entry.py` | ~200 | 六子命令参数解析与分发（init/doctor/config/cli/stream/desktop）；兼容旧入口 |
| `rivulet/paths.py` | ~70 | 用户配置目录 / 工作区 / 包内资源路径解析（仅标准库） |
| `rivulet/commands.py` | ~330 | `init` 向导、`doctor` 自检、`config path|show|get|set` |
| `rivulet/conf.py` | ~380 | 配置分层读取、环境变量覆盖、模型区解析、字段写回、脱敏 |
| `rivulet/factory.py` | ~95 | 构建 CLI 模式 Agent（可选静默、vision 注册） |
| `rivulet/plain.py` | ~100 | CLI `--plain` 单次/REPL 流式输出 |
| `rivulet/core.py` | ~2300 | 内核：LLMClient / AgentLoop / ToolRegistry / Memory / Agent / EventBus；工作区根解析 |
| `rivulet/stream/actions.py` | ~300 | DSL 文法、`ActionCommand`、`LineActionParser`、`CoordMapper` |
| `rivulet/stream/screen.py` | ~150 | `ScreenFrame`、抓帧/下采样/JPEG、视觉差分、落盘 |
| `rivulet/stream/prompts.py` | ~95 | 快/慢/观察提示词与观察文本构造 |
| `rivulet/stream/llm.py` | ~130 | `StreamLLM`、`MockStreamLLM`、模型配置解析 |
| `rivulet/stream/executor.py` | ~190 | 真实执行器（vision.act）与干跑执行器 |
| `rivulet/stream/runtime.py` | ~650 | 状态机、快慢双循环、观察线程、事件总线、取消 |
| `rivulet/stream/server.py` | ~330 | HTTP + SSE 服务与内置看板 |
| `rivulet/stream/console.py` | ~230 | 终端事件渲染与 `cua>` 交互 |
| `rivulet/desktop/pet.py` | 兼容类 | 旧 `RobotPet` 类（仅供历史单测兼容）；`main()` 已转发到 Qt `app.main` |
| `rivulet/desktop/icon.py` | ~180 | 流体关键帧七尺寸 ICO/PNG（含 16px 双轮廓与兼容 robot.* 更新） |
| `rivulet/desktop/shortcut.py` | ~75 | 桌面 `.lnk` 快捷方式（工作目录 = 工作区） |
| `rivulet/config.example.yaml` | ~140 | 配置模板（首次运行播种到用户配置目录） |
| `tests/test_stream.py` | ~390 | Stream 引擎/服务 25 项测试 |
| `tests/test_modes.py` | ~220 | 入口/配置/工厂/CLI/桌面 10 项测试 |
| `tests/test_config.py` | ~300 | 配置分层 / 环境变量 / init·doctor·config 21 项测试 |

> 调用链：`rivulet` → `entry.main()` → `init/doctor/config`（`commands.py`）/ `cli`（`cli.py` TUI / `plain.py`）/ `stream`（`stream.console` → `StreamRuntime` → `LLMClient` + `vision.act`）/ `desktop`（`desktop.app.main` → `DesktopApp` → `AmbientWindow` → daemon / `DesktopController` → 任务与审批）。

---

## 11. 归属与致谢

- **原型**：`gpa`（General Purpose Agent）由 **wangruohua** 开发——ReAct + tool-calling 通用智能体内核（`core.py` / `cli.py` / `patterns.py` / `vision/` / `oaf/` 等）。
- **Rivulet 改造**：在 gpa 原型之上重构为 CLI + Stream CUA 双模式与电子桌宠，并补齐开源发布所需的配置分层、环境变量、`init / doctor / config` 子命令、打包配置与测试。
- **借鉴**：Opensky（桌面常驻 + 无头 CLI + 动作白名单）、MiniSkydive（流式行式动作 DSL + 快慢双循环 + 屏幕观察）。
- **License**：尚未声明（发布前请补充 `LICENSE` 文件）。


## Harness 与本地扩展

- [Rivulet 与 DeepSeek Harness 功能对照](docs/HARNESS_FEATURES.md)
- [本地技能使用](docs/LOCAL_SKILLS.md)
- [记忆与知识库使用](docs/knowledge-store.md)

项目根目录的 `AGENTS.md` 可提供项目约定。也可以用 `RIVULET_PROJECT_DIR` 指定项目目录。请只加载可信的项目约定和技能。
