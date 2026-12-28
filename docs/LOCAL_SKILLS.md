# 本地技能

技能用 `SKILL.md` 保存可复用的操作说明。Rivulet 在收到任务时检查技能元数据，选中后才把正文加入提示词。技能不会安装插件、执行脚本或授予额外权限。

## 创建技能

在项目的 `.rivulet/skills/` 下创建一个目录，也可以放在工作区的 `skills/` 或 `skill/` 下。工作区默认是 `~/rivulet-workspace`，可用 `RIVULET_WORKSPACE` 更改。同名技能按项目、工作区 `skills/`、工作区 `skill/` 的顺序选择。

例如在 `.rivulet/skills/report-review/SKILL.md` 中写入

```markdown
---
name: report-review
description: Review quarterly financial reports for missing figures and inconsistent totals.
---
# 报告审查
1. 检查报告中的期间、单位和数据来源。
2. 核对合计与明细，记录无法核实的差异。
3. 列出发现和对应页码。
```

名称由英文字母、数字、下划线和连字符组成，首字符须为字母或数字。描述应说明适用任务。技能文件使用 UTF-8，大小上限为 128 KiB。

## 使用

在任务中写 `$report-review` 或 `@skill:report-review` 可明确选择技能。系统也会根据名称和描述中的词语匹配任务，每次最多选取三个技能，注入的正文合计最多 12000 字符。匹配使用简单的词语规则，可能遗漏相关技能，明确指定更可靠。

CLI 的 `/skill list` 列出本地技能和旧版 YAML 工作流。`/skill report-review` 会在当前 CLI 智能体中持续加载该技能，直到加载另一技能或重建智能体。Stream 任务按任务目标选择技能。

## 文件与权限

仅扫描上述目录下一层的技能目录。技能内部的符号链接、目录联接和路径穿越会被拒绝。工作区根目录可以是 Rivulet 同步机制创建的链接。程序接口 `read_skill_resource` 可读取技能目录内的 UTF-8 文本资源，资源不会自动注入。脚本不会自动运行，工具操作仍由现有权限和审批机制控制。请仅在技能目录中放置可信说明。
