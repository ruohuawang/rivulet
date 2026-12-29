# Rivulet

Rivulet 是一个运行在本机的个人智能体。你可以在对话窗口中处理文件和命令任务，也可以让桌面助手通过截图、鼠标和键盘操作 Windows 桌面。桌面浮球用于唤起助手并查看任务状态。

## 安装 Windows 版

1. 打开 [Rivulet 1.0.0 发布页](https://github.com/ruohuawang/rivulet/releases/tag/v1.0.0)，下载 `Rivulet-1.0.0-Windows-x64.zip`。
2. 将压缩包完整解压到一个固定目录，例如 `C:\Apps\Rivulet`。
3. 打开解压出的 `Rivulet` 文件夹，双击 `Rivulet.exe`。请保留旁边的 `_internal` 文件夹。
4. 在设置中配置模型的 API 地址、模型 ID 和密钥。桌面操作需要支持图像输入的模型。

发布页提供 SHA-256 校验文件。升级时先结束正在执行的任务并退出旧版桌面助手，再启动新版。若系统提示来源不明，请先核对下载来源和校验值。

## 日常使用

在对话框中输入普通问题即可开始聊天。需要操作电脑时，输入 `/cua 打开浏览器并进入 Hugging Face`。首次操作会询问任务授权，授权后可以在任务期间撤销。也可以点击桌面浮球，在桌面助手中直接输入任务。

桌面任务依赖当前已登录的 Windows 桌面。锁屏、权限提示、模型不支持图片或服务调用失败都可能影响执行。涉及登录凭据、付款或删除等操作时，请仔细检查授权提示。

## 安装 DSH 插件

需要 DeepSeek Harness `0.4.0-rc.1`、Node.js 24.22.3 或更新的兼容版本，以及完整的 Rivulet 1.0.0 Windows 应用目录。

1. 从发布页下载 `rivulet-cua-1.0.0.tgz`。
2. 在 PowerShell 中设置可执行文件路径。以下路径请替换为你的解压位置。

   ```powershell
   $env:RIVULET_EXE = "C:\Apps\Rivulet\Rivulet\Rivulet.exe"
   dsh plugin --profile web add "C:\Downloads\rivulet-cua-1.0.0.tgz"
   dsh plugin --profile web list --depth 0
   ```

3. 启动 `dsh web`，在 Plugins 页面确认插件已启用。在对话中选择支持图片的模型，然后输入 `/cua <任务>`。

插件通过本机回环连接使用当前 DSH 对话的模型。桌面助手中的后续任务会使用最近一次调用所选的模型。需要长期使用时，可将 `RIVULET_EXE` 设置为用户环境变量。也可参考[插件配置说明](plugins/rivulet-cua/README.md)。

如果 DSH 或桌面助手已经运行，请先结束活动任务，再重启 DSH 以加载新版插件。插件会拒绝替换正在执行任务的后台。插件停用后，如需继续使用本地模型，请在 Rivulet 设置中选择原有配置。

也可以在 DSH 的「添加插件」中直接粘贴以下地址。安装时 DSH 会读取 GitHub 发布附件。

```text
https://github.com/ruohuawang/rivulet/releases/download/v1.0.0/rivulet-cua-1.0.0.tgz
```

插件目前通过此地址分发。要在 npm 包名输入框中使用 `rivulet-cua`，需要先将插件发布到 npm。

## 桌面快捷方式

Windows 版可在解压目录运行以下命令创建或更新当前用户的 Rivulet 快捷方式。

```powershell
.\Rivulet.exe desktop --install-shortcut
```

快捷方式通过本地启动器在每次启动时选择已登记安装目录中版本最高的可用程序。新版本请使用 `rivulet-版本号\Rivulet\Rivulet.exe` 的目录结构。旧版仍在运行时，启动器会提示先结束任务并退出旧版。

## 安装 Canvas

打开长期任务工作台，选择「从链接安装」，使用默认的官方 GitHub 发布链接即可。也可以从发布页下载 `rivulet_canvas-3.4.0-py3-none-any.whl`，通过「安装 / 更新画布」选择本地文件。安装后可打开浏览器画布。

也可以在命令行安装。

```powershell
.\Rivulet.exe canvas install "C:\Downloads\rivulet_canvas-3.4.0-py3-none-any.whl"
.\Rivulet.exe canvas status
```

安装器会校验静态资源清单，只读取允许的资源，不执行 wheel 中的 Python 代码。画布中的 JavaScript 会在本机浏览器运行，请使用可信来源的安装包。详见 [Canvas 安装说明](docs/CANVAS_INSTALL.md)。

## 从源码运行

在仓库根目录创建 Python 虚拟环境并安装桌面依赖。以下命令适用于 Windows PowerShell。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[desktop,vision]"
.\.venv\Scripts\python.exe -m rivulet init
.\.venv\Scripts\python.exe -m rivulet doctor
.\.venv\Scripts\python.exe -m rivulet desktop
```

命令行模式可使用 `python -m rivulet cli --plain "解释这个项目"`。浏览器工具需要额外安装 `browser` 依赖并按 Playwright 的说明安装浏览器。

## 记忆、知识和技能

记忆和知识保存在工作区的 SQLite 文件中。只有显式启用上下文检索的记录才会在匹配任务时发送给模型。数据库未加密，请勿保存密钥。

```powershell
.\Rivulet.exe knowledge put memory "报告偏好" --content "使用简体中文" --use-in-context
.\Rivulet.exe knowledge search "报告"
```

项目技能可放在 `.rivulet/skills/<名称>/SKILL.md`。任务中写 `$名称` 可明确选用技能。项目根目录的 `AGENTS.md` 可提供项目约定。

- [记忆与知识库](docs/knowledge-store.md)
- [本地技能](docs/LOCAL_SKILLS.md)
- [与 DeepSeek Harness 的功能对照](docs/HARNESS_FEATURES.md)
- [CUA 使用说明](docs/UNIFIED_CUA.md)
- [版本记录](CHANGELOG.md)

Rivulet 的原型来自 wangruohua 开发的 gpa（General Purpose Agent）。项目也参考了 Opensky 的桌面常驻形式和 MiniSkydive 的流式电脑操作设计。
