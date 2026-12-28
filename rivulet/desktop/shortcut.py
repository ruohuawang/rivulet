"""桌面快捷方式安装 — 在桌面创建「Rivulet」.lnk（Windows）。

快捷方式目标为 pythonw.exe -m rivulet desktop（默认进入 Qt AmbientWindow 流体角色），
开发源码存在时工作目录为仓库根目录，安装版使用工作区目录。图标为 rivulet/desktop/assets/rivulet.ico；
pythonw 启动无控制台窗口。旧兼容文件名 robot.ico 内容已同步为流体关键帧。
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from rivulet.desktop.icon import ICO_PATH, generate_assets

__all__ = ["install_shortcut", "desktop_dir"]


def desktop_dir() -> Path:
    """获取当前用户桌面目录（兼容 OneDrive 重定向）。"""
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-Command", "[Environment]::GetFolderPath('Desktop')"],
            capture_output=True, text=True, timeout=15,
        )
        out = (r.stdout or "").strip().splitlines()
        if out:
            p = Path(out[-1].strip())
            if p.is_dir():
                return p
    except Exception:
        pass
    return Path(os.path.expanduser("~")) / "Desktop"


def install_shortcut(name: str = "Rivulet") -> Path:
    """在桌面创建启动 Rivulet（Organic Flow Qt 角色）的快捷方式，返回 .lnk 路径。"""
    ico, _png = generate_assets(force=False)
    desktop = desktop_dir()
    from rivulet.paths import resolve_workspace_dir
    source_root = Path(__file__).resolve().parents[2]
    # Editable/source launches must resolve this checkout even when a different
    # Python installation or working directory has an older package.
    workdir = (source_root if (source_root / "pyproject.toml").is_file()
               and (source_root / "rivulet" / "__main__.py").is_file()
               else resolve_workspace_dir())
    try:
        workdir.mkdir(parents=True, exist_ok=True)
    except OSError:
        workdir = Path.home()
    exe = Path(sys.executable)
    pythonw = exe.with_name("pythonw.exe")
    target = pythonw if pythonw.exists() else exe
    lnk = desktop / f"{name}.lnk"

    def q(p) -> str:
        return str(p).replace("'", "''")

    ps = (
        "$ws = New-Object -ComObject WScript.Shell; "
        f"$s = $ws.CreateShortcut('{q(lnk)}'); "
        f"$s.TargetPath = '{q(target)}'; "
        "$s.Arguments = '-m rivulet desktop'; "
        f"$s.WorkingDirectory = '{q(workdir)}'; "
        f"$s.IconLocation = '{q(ico)},0'; "
        "$s.Description = 'Rivulet - Organic Flow 桌面智能体'; "
        "$s.Save()"
    )
    r = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps],
        capture_output=True, text=True, timeout=30,
    )
    if r.returncode != 0 or not lnk.exists():
        raise RuntimeError(f"创建快捷方式失败: {(r.stderr or r.stdout or '').strip()}")
    return lnk
