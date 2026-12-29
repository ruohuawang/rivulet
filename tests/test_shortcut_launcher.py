import json
import os
import subprocess
from pathlib import Path

import pytest


pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell launcher")
SCRIPT = Path(__file__).resolve().parents[1] / "rivulet" / "desktop" / "launch_latest.ps1"


def test_launcher_ignores_unrelated_and_invalid_paths(tmp_path):
    config = tmp_path / "locations.json"
    config.write_text(json.dumps({"roots": [str(tmp_path)], "executables": []}), encoding="utf-8")
    (tmp_path / "rivulet-other" / "Rivulet").mkdir(parents=True)
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
         str(SCRIPT), "-ConfigPath", str(config), "-ListOnly"],
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "null"


def test_launcher_selects_highest_verified_version(tmp_path):
    # Compile a tiny, isolated executable that only prints a version.
    for directory_version, reported in [("0.9.8", "0.9.8"), ("1.10.0", "1.10.0"), ("2.0.0", "0.1.0")]:
        folder = tmp_path / ("rivulet-" + directory_version) / "Rivulet"
        folder.mkdir(parents=True)
        code = ('using System; public class Entry { public static void Main() { '
                f'Console.WriteLine("{reported}");' + ' } }')
        source = tmp_path / ("probe_" + directory_version.replace(".", "_") + ".cs")
        source.write_text(code, encoding="utf-8")
        compile_script = (
            "$ErrorActionPreference='Stop'; "
            f"$code=Get-Content -Raw -LiteralPath '{str(source).replace(chr(39), chr(39)*2)}'; "
            f"Add-Type -TypeDefinition $code -OutputType ConsoleApplication -OutputAssembly "
            f"'{str(folder / 'Rivulet.exe').replace(chr(39), chr(39)*2)}'"
        )
        subprocess.run(["powershell.exe", "-NoProfile", "-Command", compile_script],
                       capture_output=True, text=True, check=True, timeout=30)
    config = tmp_path / "locations.json"
    config.write_text(json.dumps({"roots": [str(tmp_path)], "executables": []}), encoding="utf-8")
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
         str(SCRIPT), "-ConfigPath", str(config), "-ListOnly"],
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    found = json.loads(result.stdout)
    assert found["version"] == "1.10.0"
    assert Path(found["path"]) == tmp_path / "rivulet-1.10.0" / "Rivulet" / "Rivulet.exe"


def test_install_updates_existing_links_by_default(tmp_path, monkeypatch):
    from rivulet.desktop import shortcut

    desktop = tmp_path / "Desktop"
    desktop.mkdir()
    old_link = desktop / "Rivulet 新版.lnk"
    old_link.touch()
    start = tmp_path / "Startup"
    start.mkdir()
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    monkeypatch.setattr(shortcut, "desktop_dir", lambda: desktop)
    commands = []

    def powershell(command, **kwargs):
        commands.append(command)
        return str(start) if "GetFolderPath('StartMenu')" in command else ""

    monkeypatch.setattr(shortcut, "_powershell", powershell)
    shortcut.install_shortcut()
    assert any(str(old_link) in command for command in commands)
    launcher = tmp_path / "Local" / "Rivulet" / "launcher" / "launch_latest.ps1"
    assert launcher.read_bytes().startswith(b"\xef\xbb\xbf")
    link_commands = [command for command in commands if "CreateShortcut" in command]
    assert all(str(launcher) in command and "{_quote" not in command for command in link_commands)
