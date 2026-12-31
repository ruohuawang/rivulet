# Organic Glass 2.0

桌面端沿用 Organic Flow 的三层闭合曲线、连续相位和状态动画。标题栏与品牌位置使用
`BrandOrbWidget`，桌面悬浮助手保留原有尺寸。几何参数保持在
`design/tokens.json` 的 `flow` 中。

## 对话与执行

对话侧栏可进入任务工作台和 Teach。右侧执行监视器支持收起，窄窗口自动收起。
原生 CUA 工具回执提供路由、待执行数量和已验证动作标识。批处理仅统计回执中明确
标记为 VERIFIED 的动作，重复标识只计一次。暂停和继续绑定当前对话的 CUA 范围。
“暂停并打开助手”先暂停该范围，再打开桌面助手。桌面助手使用自身的授权流程。
普通模型回复和没有原生回执的操作不会生成虚构的动作统计。

## 任务与 Teach

V3 工作台提供状态筛选、任务列表和所选任务的运行时间线。时间线来自 daemon 的
任务运行记录，选择任务后随工作台轮询更新。原有工作台继续提供任务创建和活动卡片。
Teach 保留目标窗口录制、视频导入、证据审阅、参数与验证条件编辑、草稿保存和版本注册。
试运行由用户主动触发。视频中的输入语义需要人工复核。

## 设计令牌

`design/tokens.json` 是共享源文件。修改后运行
`python scripts/generate_design_tokens.py` 更新 Python、TypeScript 和 CSS 输出。
使用 `python scripts/generate_design_tokens.py --check` 检查同步状态。
浅色和深色主题继续共享 L0 至 L3 材质层，原有状态色与 Orb 几何保持独立。
