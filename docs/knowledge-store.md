# 本地记忆与知识库

Rivulet 使用工作区下的 `memory/knowledge.sqlite3` 保存用户明确写入的记录。`memory` 用于偏好和经验，`knowledge` 用于领域资料。两者支持检索、覆盖和删除。工作区默认为 `RIVULET_WORKSPACE` 指定的目录，未设置时使用 `~/rivulet-workspace`。

## 管理记录

Windows 版可在解压目录使用 `.\Rivulet.exe knowledge --help` 查看命令。以下示例使用源码安装的 Python 环境。Windows 可将 `python -m rivulet.knowledge` 替换为 `.\Rivulet.exe knowledge`。

```powershell
python -m rivulet.knowledge put memory "报告偏好" --content "报告使用简体中文，先给结论" --use-in-context
python -m rivulet.knowledge put knowledge "部署流程" --file .\deploy-notes.txt --use-in-context
python -m rivulet.knowledge search "部署"
python -m rivulet.knowledge delete knowledge "部署流程"
```

`--file` 读取 UTF-8 文本，最多 16000 字符。相同作用域、类型和键的写入会覆盖原记录。省略 `--use-in-context` 时，记录仅供显式检索。覆盖记录时需要重新指定该选项才能继续允许注入。

可以指定工作区和作用域，选项放在子命令之前。

```powershell
python -m rivulet.knowledge --workspace C:\work\demo --scope project:demo put knowledge "数据库" --content "使用 SQLite"
python -m rivulet.knowledge --workspace C:\work\demo --scope project:demo search "数据库"
```

自动上下文仅检索默认 `workspace` 作用域中已允许注入的记录。其他作用域可通过 CLI 显式检索。检索支持英文词和中文双字词匹配，最多选取五条记录，注入文本最多 2400 字符。没有匹配时不会注入内容。

## 数据与权限

记录默认不会发送给模型。启用 `--use-in-context` 后，匹配内容可能随任务发送至配置的模型服务。请勿为包含密码、令牌或其他敏感信息的记录启用该选项。记录以本地 SQLite 文件保存，没有加密。引用内容仅供参考，不授予工具权限。现有 `memory/memory.json` 和 `knowledge/` 文件保持原样，不会自动导入。需要使用其中资料时，可显式导入适当的文本内容。
