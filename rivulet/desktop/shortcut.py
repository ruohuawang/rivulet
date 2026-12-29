"""Windows shortcuts backed by a version-selecting local launcher."""
from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

__all__ = ["install_shortcut", "desktop_dir"]


def _powershell(script: str, timeout: int = 30) -> str:
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if result.returncode:
        raise RuntimeError(result.stderr or result.stdout or "PowerShell failed")
    return result.stdout.strip()


def _quote(value) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def desktop_dir() -> Path:
    try:
        value = _powershell(
            "[Console]::OutputEncoding = [Text.Encoding]::UTF8; "
            "[Environment]::GetFolderPath('Desktop')"
        )
        if value and Path(value).is_dir():
            return Path(value)
    except (OSError, RuntimeError, subprocess.SubprocessError):
        pass
    return Path.home() / "Desktop"


def install_shortcut(name: str = "Rivulet", *, update_existing: bool = True) -> Path:
    """Install a launch-time version selector. Existing processes are left alone."""
    if os.name != "nt":
        raise RuntimeError("快捷方式仅支持 Windows")
    launcher = Path(os.environ["LOCALAPPDATA"]) / "Rivulet" / "launcher"
    launcher.mkdir(parents=True, exist_ok=True)
    resource = Path(__file__).with_name("launch_latest.ps1")
    script = launcher / "launch_latest.ps1"
    # Windows PowerShell 5 reads UTF-8 scripts without a BOM as the ANSI code page.
    script.write_text(resource.read_text(encoding="utf-8-sig"), encoding="utf-8-sig")
    icon = launcher / "rivulet.ico"
    bundled_icon = Path(__file__).parent / "assets" / "rivulet.ico"
    if bundled_icon.is_file():
        shutil.copyfile(bundled_icon, icon)

    source = Path(__file__).resolve().parents[2]
    frozen = bool(getattr(sys, "frozen", False))
    roots: list[str] = []
    executables = [str(Path(os.environ["LOCALAPPDATA"]) / "Rivulet" / "app" / "Rivulet.exe")]
    config_path = launcher / "locations.json"
    try:
        previous = json.loads(config_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        previous = {}
    roots.extend(previous.get("roots", []))
    executables.extend(previous.get("executables", []))
    if frozen:
        current = Path(sys.executable).resolve()
        executables.append(str(current))
        if current.parent.name.lower() == "rivulet" and current.parent.parent.name.lower().startswith("rivulet-"):
            roots.append(str(current.parent.parent.parent))
    elif (source / "pyproject.toml").is_file() and (source / "rivulet" / "__main__.py").is_file():
        roots.append(str(source.parent))
        executables.append(str(source.parent / "rivulet-current" / "Rivulet" / "Rivulet.exe"))
    config = {
        "roots": list(dict.fromkeys(roots)),
        "executables": list(dict.fromkeys(executables)),
    }
    # Keep a source fallback for development installations without a built EXE.
    if not frozen and (source / "pyproject.toml").is_file():
        python = Path(sys.executable)
        pythonw = python.with_name("pythonw.exe")
        config["source"] = str(source)
        config["python"] = str(pythonw if pythonw.exists() else python)
    elif previous.get("source") and previous.get("python"):
        config["source"] = previous["source"]
        config["python"] = previous["python"]
    config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")

    desktop = desktop_dir()
    link = desktop / f"{name}.lnk"
    links = [link]
    if update_existing:
        # Only Rivulet-named shortcuts in the current user's known shell folders.
        locations = [desktop]
        try:
            paths = _powershell(
                "[Console]::OutputEncoding = [Text.Encoding]::UTF8; "
                "[Environment]::GetFolderPath('StartMenu'); "
                "[Environment]::GetFolderPath('Startup')"
            )
            locations.extend(Path(p) for p in paths.splitlines() if p)
        except (OSError, RuntimeError, subprocess.SubprocessError):
            pass
        for directory in locations:
            if directory.is_dir():
                links.extend(directory.rglob("Rivulet*.lnk"))
    for item in dict.fromkeys(links):
        show_chat = item == link or item.stem.lower().endswith("新版")
        launcher_args = '-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File "' + str(script) + '"'
        # Preserve explicit chat behavior from existing links.
        ps = (
            "$ws = New-Object -ComObject WScript.Shell; "
            f"$s = $ws.CreateShortcut({_quote(item)}); "
            f"$chat = ($s.Arguments -match '--show-chat|-ShowChat' -or {_quote(bool(show_chat))} -eq 'True'); "
            "$s.TargetPath = (Get-Command powershell.exe).Source; "
            f"$s.Arguments = {_quote(launcher_args)}; "
            "if ($chat) { $s.Arguments += ' -ShowChat' }; "
            f"$s.WorkingDirectory = {_quote(launcher)}; "
            f"if (Test-Path -LiteralPath {_quote(icon)}) {{ $s.IconLocation = {_quote(str(icon) + ',0')} }}; "
            "$s.Description = 'Rivulet - 启动本地最新版'; $s.Save()"
        )
        _powershell(ps)
    return link
