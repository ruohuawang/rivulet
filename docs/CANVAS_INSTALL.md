# 安装 Rivulet Canvas

Canvas 是 Rivulet 工作台的可选画布。安装文件为
`rivulet_canvas-3.4.0-py3-none-any.whl`。Rivulet 读取其中的静态网页资源，
不会导入或执行 wheel 中的 Python 代码。

## 在桌面版安装

1. 打开 Rivulet 的长期任务工作台。
2. 选择「安装 / 更新画布」，选取来自可信来源的 wheel。
3. 安装完成后，Rivulet 会尝试打开浏览器画布。以后可从工作台打开画布。

也可以选择「从链接安装」，粘贴官方 GitHub 发布页的 wheel 下载链接。
下载和校验在后台进行。仅接受 `ruohuawang/rivulet` 的发布资源，
并核对内置的 SHA-256。链接不能指向其他仓库或文件。

桌面版需要连接本地后台才能申请浏览器会话。若浏览器未打开，请检查后台状态，
随后点击「浏览器画布」。画布运行在本机回环地址，数据接口需要会话授权。
安装位置为用户配置目录下的 `extensions/canvas`。同一用户运行的 Rivulet
实例会使用当前启用的资源。

## 命令行安装

Windows 解压版在包含 `Rivulet.exe` 的目录运行

```powershell
.\Rivulet.exe canvas install "C:\Downloads\rivulet_canvas-3.4.0-py3-none-any.whl"
.\Rivulet.exe canvas status
```

也可直接传入官方链接

```powershell
.\Rivulet.exe canvas install "https://github.com/ruohuawang/rivulet/releases/download/v1.0.0/rivulet_canvas-3.4.0-py3-none-any.whl"
```

源码环境可将 `.\Rivulet.exe` 替换为 `python -m rivulet`。安装只读取允许的
资源文件，并核对清单、大小和 SHA-256。清单校验可以发现损坏，无法证明发布者身份，
因此请仅安装可信来源的包。画布中的 JavaScript 会在本机浏览器中运行。

安装包可从 [Rivulet 1.0.0 发布页](https://github.com/ruohuawang/rivulet/releases/tag/v1.0.0) 下载。
