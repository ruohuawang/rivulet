# Rivulet

Rivulet 是一个运行在本机的个人智能体。你可以在桌面对话窗口里提问、整理项目对话，也可以让它观察屏幕并操作应用。桌面助手常驻在屏幕边缘，点击即可输入任务。

桌面版支持 Windows。CLI 和部分服务功能也可在其他支持 Python 的系统上使用。电脑操作需要可用的图形桌面，视觉任务需要支持图片输入的模型。

## Windows 安装

准备 Python 3.10 或更新版本和 Git。以下命令在 PowerShell 中运行。建议使用 64 位 Python。

### 从源码安装

先克隆仓库并进入项目目录。

~~~powershell
git clone https://github.com/ruohuawang/rivulet.git
Set-Location rivulet
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -e ".[desktop,vision]"
~~~

如果系统中使用 Python 启动器，可以用 `py -3 -m venv .venv` 创建环境。后续命令直接调用虚拟环境里的程序， PowerShell 无需启用激活脚本。

运行配置向导，填写模型服务地址、模型名称和 API Key。

~~~powershell
.\.venv\Scripts\rivulet.exe init
.\.venv\Scripts\rivulet.exe doctor
~~~

API Key 保存在本机用户配置中。请检查配置路径，并避免将密钥写入仓库。使用兼容 OpenAI 接口的服务时，填写服务商提供的 API 基础地址和模型 ID。

### 启动桌面版

~~~powershell
.\.venv\Scripts\rivulet.exe desktop
~~~

启动后会出现桌面助手。点击助手输入任务，或从托盘菜单打开对话窗口。需要启动时同时打开对话窗口，可以运行

~~~powershell
.\.venv\Scripts\rivulet.exe desktop --show-chat
~~~

创建桌面快捷方式可以运行

~~~powershell
.\.venv\Scripts\rivulet.exe desktop --install-shortcut
~~~

升级后如果仍看到旧窗口，请先从托盘退出旧版 Rivulet，再启动新版。已有任务运行时，请等任务结束或在界面中停止任务。

## 使用对话和电脑操作

在对话窗口选择已配置的模型，输入消息后按 Enter 发送。Shift+Enter 插入换行。项目菜单可用于整理对话，消息菜单提供复制、编辑、重试和历史版本等操作。

需要操作桌面时，可以直接描述目标，也可以在消息前加上 `/cua`。例如

~~~text
/cua 打开记事本，输入今天的待办事项
~~~

请先在没有敏感内容的桌面上试用。CUA 会根据屏幕内容执行操作，授权范围和最大操作步骤可在控制中心查看。任务运行期间可以停止任务或撤销授权。模型服务可能收到任务文本和屏幕截图，请根据内容选择可信的服务端点。

## 可选的浏览器工具

桌面 CUA 可以操作屏幕上的浏览器。普通对话如需使用浏览器工具，请安装对应的 Playwright 运行时。

~~~powershell
.\.venv\Scripts\python.exe -m pip install -e ".[browser]"
.\.venv\Scripts\python.exe -m playwright install firefox
~~~

在对话设置中启用浏览器工具并配置允许的网站。使用 Chromium 时，将安装命令中的 `firefox` 换成 `chromium`，并在设置中选择对应浏览器。

## DeepSeek Harness 插件

仓库的 `plugins/rivulet-cua` 提供 DSH 插件。准备好 DeepSeek Harness CLI 和 Node.js 24.22.3 或更新版本后，在仓库根目录打包并安装到 web profile。

~~~powershell
npm.cmd pack .\plugins\rivulet-cua
dsh plugin --profile web add .\rivulet-cua-0.4.22.tgz
dsh plugin --profile web list --depth 0
dsh web
~~~

在 DSH 的插件页面启用 Rivulet CUA。在对话中选择支持图片输入的模型，然后输入 `/cua` 和任务描述。桌面助手也可以接收任务，并使用最近一次调用所用的 DSH 模型。

插件通过独立应用的入口连接 Rivulet。请先按下文打包步骤生成 Windows 应用，或准备已有的 Windows 应用目录。在启动 DSH 前设置可执行文件路径。

~~~powershell
$env:RIVULET_EXE = (Resolve-Path .\dist\Rivulet\Rivulet.exe).Path
dsh web
~~~

如果使用独立 Windows 应用包，请将路径改为包内的 `Rivulet.exe`。切换模型来源前请先结束正在运行的电脑任务。

## 命令行

~~~powershell
.\.venv\Scripts\rivulet.exe cli --plain "你好"
.\.venv\Scripts\rivulet.exe config path
.\.venv\Scripts\rivulet.exe doctor --ping
~~~

工作区默认位于用户主目录下的 `rivulet-workspace`。可以通过 `RIVULET_WORKSPACE` 指定其他目录。对话记录和运行数据可能包含个人信息，请妥善保管工作区。

## 开发与打包

安装测试工具后可运行 Python 测试。部分 Qt 测试可在无显示环境中使用 offscreen 平台。

~~~powershell
.\.venv\Scripts\python.exe -m pip install pytest
$env:QT_QPA_PLATFORM = "offscreen"
.\.venv\Scripts\python.exe -m pytest tests/test_chat_computer.py tests/test_chat_lifecycle.py
Remove-Item Env:QT_QPA_PLATFORM
~~~

Windows 独立应用使用 PyInstaller 打包。先安装桌面和视觉依赖，再运行

~~~powershell
.\.venv\Scripts\python.exe -m pip install pyinstaller
.\.venv\Scripts\python.exe -m PyInstaller Rivulet.spec
~~~

产物位于 `dist\Rivulet`。运行或分发时请保留整个目录，包括 `_internal`。从应用目录运行 `Rivulet.exe desktop --show-chat` 可以打开对话窗口。

可选画布位于 `canvas`，使用项目中的 pnpm 锁文件安装依赖后运行 `pnpm build`。Python 包中包含已构建的画布资源。

## 归属

Rivulet 的原型来自 wangruohua 的 gpa。项目也参考了 Opensky 的桌面常驻方式和 MiniSkydive 的流式电脑操作思路。随仓库分发的第三方资源许可见相应资源目录。

