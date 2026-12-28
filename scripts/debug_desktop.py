"""Rivulet 统一 Debug 启动入口与启动诊断（防陈旧构建 / 防旧机器人入口复发）。

用户统一 Debug 命令（任意 cwd 均可）：
    C:/Python313/python.exe C:/agents/rivulet/scripts/debug_desktop.py

仅诊断不启动 GUI：
    C:/Python313/python.exe C:/agents/rivulet/scripts/debug_desktop.py --diagnose-only --report build/debug_diag.json

严格检查（发现 launcher / entry_points / 源码导入路径不一致时退出码非零）：
    C:/Python313/python.exe C:/agents/rivulet/scripts/debug_desktop.py --check

离线隔离验收（只连隔离 FakeModel daemon，录屏并优雅退出）：
    C:/Python313/python.exe C:/agents/rivulet/scripts/debug_desktop.py --offline \
        --daemon-workspace <隔离workspace> --duration 11 --report-dir <输出目录>

诊断内容：命令行、解释器、cwd、git HEAD/dirty、rivulet.__file__ 实际导入路径、
pyproject.toml 入口 vs 已安装 dist-info entry_points.txt vs EXE 内嵌入口、
launcher SHA256、build/lib 陈旧副本比对，以及启动后的实际窗口类与 Orb 类。
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import importlib.metadata
import importlib.util
import json
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _git(*args: str) -> str:
    try:
        return subprocess.check_output(["git", *args], cwd=str(REPO_ROOT),
                                       encoding="utf-8", errors="replace").strip()
    except Exception as exc:
        return f"<git error: {exc}>"


def _remediation_text() -> str:
    return (
        f"Debug 加载的 rivulet 源码根不是预期仓库 {REPO_ROOT}（可能由旧 editable finder、"
        f"其他 site-packages 副本、错误 cwd 命名空间包或 IDE 错误解释器劫持）。"
        f"修复命令：1) 固定解释器 C:/Python313/python.exe 启动 "
        f"{REPO_ROOT / 'scripts' / 'debug_desktop.py'}；"
        f"2) 修复正式 editable 指向：C:/Python313/python.exe -m pip install -e C:/agents/rivulet "
        f"--no-deps --no-build-isolation；"
        f"3) 临时指定源码：set PYTHONPATH={REPO_ROOT}（cwd 设为 {REPO_ROOT}），并确认未从父目录把外层目录当作 rivulet 命名空间包导入。"
    )


def _module_source_guard() -> dict:
    """Verify loaded/spec-resolved rivulet modules belong to this repo's source tree."""
    expected_pkg = (REPO_ROOT / "rivulet").resolve()
    checked: dict[str, dict] = {}
    errors: list[str] = []

    def _norm(p: str) -> str:
        return os.path.normcase(str(Path(p).resolve()))

    exp_init = _norm(str(expected_pkg / "__init__.py"))
    for name in ("rivulet", "rivulet.desktop.app", "rivulet.desktop.pet", "rivulet.desktop.brand",
                 "rivulet.desktop.icon", "rivulet.desktop.orb"):
        f = None
        mod = sys.modules.get(name)
        if mod is not None:
            f = getattr(mod, "__file__", None)
        else:
            try:
                spec = importlib.util.find_spec(name)
                f = spec.origin if spec is not None else None
            except Exception as exc:
                errors.append(f"{name}: find_spec failed: {type(exc).__name__}: {exc}")
        exists = bool(f and Path(f).is_file())
        under = bool(exists and _norm(f).startswith(os.path.normcase(str(expected_pkg)) + os.sep))
        info = {"__file__": str(f) if f else None, "exists": exists, "under_expected_root": under}
        if name == "rivulet":
            info["exact_init_file"] = bool(f and exists and _norm(f) == exp_init)
            if not info["exact_init_file"]:
                errors.append(f"rivulet __file__ mismatch or namespace package: {f}")
        checked[name] = info
        if not (exists and under):
            errors.append(f"{name} resolves outside expected repo: {f}")

    pkg_paths = getattr(sys.modules.get("rivulet"), "__path__", None) or []
    bad_search_paths = [
        str(p) for p in pkg_paths
        if not (_norm(str(p)) == os.path.normcase(str(expected_pkg))
                or _norm(str(p)).startswith(os.path.normcase(str(expected_pkg)) + os.sep))
    ]
    if bad_search_paths:
        errors.append(f"rivulet.__path__ contains foreign directories: {bad_search_paths}")

    pet_path = expected_pkg / "desktop" / "pet.py"
    if pet_path.is_file():
        tree = ast.parse(pet_path.read_text(encoding="utf-8"))
        if any(isinstance(node, ast.ClassDef) and node.name == "RobotPet"
               for node in ast.walk(tree)):
            errors.append("发现已废弃的 Tk RobotPet 实现")

    pyside6_available = importlib.util.find_spec("PySide6") is not None
    if not pyside6_available:
        errors.append(f"PySide6 missing in interpreter {sys.executable}; use C:/Python313/python.exe")

    ok = not errors
    return {
        "ok": ok,
        "expected_root": str(REPO_ROOT),
        "expected_package": str(expected_pkg),
        "python_executable": sys.executable,
        "pyside6_available": pyside6_available,
        "modules": checked,
        "errors": errors,
        "remediation": _remediation_text(),
    }


def collect_diagnostics() -> dict:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    expected_console = dict(pyproject.get("project", {}).get("scripts", {}))
    expected_gui = dict(pyproject.get("project", {}).get("gui-scripts", {}))
    expected_all = {**expected_console, **expected_gui}

    import rivulet
    import rivulet.desktop.app as app_mod

    rivulet_file = Path(rivulet.__file__).resolve()
    in_checkout_repo = str(rivulet_file).lower().startswith(str(REPO_ROOT).lower() + os.sep)

    dist_info_ep_path = None
    dist_info_ep = {}
    dist_version = None
    try:
        dist = importlib.metadata.distribution("rivulet-agent")
        dist_version = dist.version
        ep_text = dist.read_text("entry_points.txt")  # PEP 660 editable dist.files 可能不含 entry_points.txt
        import sysconfig
        candidates = sorted((Path(sysconfig.get_paths()["purelib"])).glob(
            "rivulet_agent-*.dist-info/entry_points.txt"))
        if candidates:
            dist_info_ep_path = str(candidates[0].resolve())
        if ep_text:
            current = ""
            for line in ep_text.splitlines():
                line = line.strip()
                if line.startswith("["):
                    current = line[1:-1]
                    dist_info_ep[current] = {}
                elif "=" in line and current:
                    k, v = line.split("=", 1)
                    dist_info_ep.setdefault(current, {})[k.strip()] = v.strip()
    except Exception as exc:
        dist_info_ep = {"error": str(exc)}

    ep_points_match = True
    ep_mismatches = []
    for section, mapping in (("console_scripts", expected_console),
                             ("gui_scripts", expected_gui)):
        for name, target in mapping.items():
            got = (dist_info_ep.get(section) or {}).get(name)
            if got != target:
                ep_points_match = False
                ep_mismatches.append({"section": section, "name": name,
                                      "expected": target, "installed": got})

    import sysconfig
    scripts_dir = Path(sysconfig.get_path("scripts"))
    launchers = {}
    for name, target in expected_all.items():
        exe = scripts_dir / f"{name}.exe"
        info = {"path": str(exe), "exists": exe.exists()}
        if exe.exists():
            raw = exe.read_bytes()
            mod_name, _, func_name = target.partition(":")
            needle = f"from {mod_name} import {func_name}".encode("ascii")
            embedded = [m.decode("ascii", "replace")
                        for m in re.findall(rb"from rivulet[ -~]*", raw)]
            info.update({
                "size": len(raw), "mtime_unix": exe.stat().st_mtime, "sha256": _sha256(exe),
                "embedded_imports": embedded,
                "embedded_matches_pyproject": needle in raw,
            })
            if not info["embedded_matches_pyproject"]:
                ep_points_match = False
                ep_mismatches.append({"launcher": str(exe), "expected": needle.decode(),
                                      "embedded": embedded})
        else:
            info["embedded_matches_pyproject"] = False
            ep_points_match = False
            ep_mismatches.append({"launcher": str(exe), "error": "missing launcher exe"})
        launchers[name] = info

    build_lib_checks = {}
    for rel in ("rivulet/desktop/app.py", "rivulet/desktop/pet.py",
                "rivulet/desktop/model_profiles.py", "rivulet/entry.py"):
        src = REPO_ROOT / rel
        bld = REPO_ROOT / "build" / "lib" / rel
        entry = {"source_sha256": _sha256(src) if src.exists() else None,
                 "build_lib_exists": bld.exists()}
        if bld.exists():
            entry["build_lib_sha256"] = _sha256(bld)
            entry["matches_source"] = entry["build_lib_sha256"] == entry["source_sha256"]
            if not entry["matches_source"]:
                entry["note"] = "build/lib 副本与当前源码哈希不同（陈构建缓存；正式入口不经 build/lib 导入）"
        build_lib_checks[rel] = entry

    git_status = _git("status", "--porcelain")
    diag = {
        "command": " ".join([sys.executable, *sys.argv]),
        "python_executable": sys.executable,
        "python_version": sys.version,
        "cwd": os.getcwd(),
        "sys_path_first4": sys.path[:4],
        "repo_root": str(REPO_ROOT),
        "git_head_sha": _git("rev-parse", "HEAD"),
        "git_branch": _git("rev-parse", "--abbrev-ref", "HEAD"),
        "git_status_porcelain": git_status,
        "git_dirty": bool(git_status),
        "rivulet_version_installed": dist_version,
        "rivulet_file": str(rivulet_file),
        "app_module_file": str(Path(app_mod.__file__).resolve()),
        "rivulet_file_in_checkout_repo": in_checkout_repo,
        "pyproject_console_scripts": expected_console,
        "pyproject_gui_scripts": expected_gui,
        "dist_info_entry_points_path": dist_info_ep_path,
        "dist_info_entry_points": dist_info_ep,
        "launchers": launchers,
        "entry_consistency_ok": bool(ep_points_match and in_checkout_repo),
        "entry_mismatches": ep_mismatches,
        "build_lib_checks": build_lib_checks,
        "remediation_hint": (
            "若 entry_consistency_ok=false：在仓库根目录执行 "
            "C:/Python313/python.exe -m pip install -e . --no-deps --no-build-isolation "
            "刷新 launcher 与 dist-info，并使用本脚本启动 Debug（固定解释器与源码路径）。"),
    }
    try:
        from rivulet.desktop.brand import brand_diagnostics, brand_icon_paths
        diag["brand_diagnostics"] = brand_diagnostics()
        diag["brand_icon"] = brand_icon_paths()
    except Exception as exc:
        diag["brand_error"] = f"{type(exc).__name__}: {exc}"
    source_guard = _module_source_guard()
    diag["module_source_guard"] = source_guard
    diag["strict_source_ok"] = bool(source_guard["ok"])
    return diag


def _write_json_atomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _write_outputs(diag: dict, out_dir: Path | None, report: str | None,
                   write_report: bool = False) -> None:
    if out_dir:
        _write_json_atomic(out_dir / "debug_diagnostics.json", diag)
    if report and write_report:
        rp = Path(report)
        rp.parent.mkdir(parents=True, exist_ok=True)
        rp.write_text(json.dumps(diag, ensure_ascii=False, indent=2), encoding="utf-8")


def _run_e3_brand_sequence(app, out_dir: Path, matches_fn) -> None:
    """Non-blocking Qt timer sequence with file handshakes for external OS screenshots."""
    import time
    from PySide6.QtCore import QPoint, QPointF, QRect, QTimer, QEvent
    from PySide6.QtGui import QEnterEvent
    from PySide6.QtWidgets import QApplication
    from rivulet.desktop.brand import apply_brand_icon, brand_diagnostics, brand_icon_paths

    ambient = app._ambient
    icons = brand_icon_paths()

    def _widget_info(w) -> dict:
        g = w.mapToGlobal(QPoint(0, 0))
        return {
            "class": type(w).__qualname__,
            "module": type(w).__module__,
            "title": w.windowTitle(),
            "hwnd": int(w.winId()),
            "x": int(g.x()), "y": int(g.y()),
            "w": int(w.width()), "h": int(w.height()),
            "icon_is_null": bool(w.windowIcon().isNull()),
            "icon_matches_brand": bool(matches_fn(w.windowIcon())),
        }

    def _hover_enter():
        lc = QPointF(ambient.width() / 2.0, ambient.height() / 2.0)
        gc = QPointF(ambient.mapToGlobal(ambient.rect().center()))
        QApplication.sendEvent(ambient, QEnterEvent(lc, lc, gc))

    def _hover_leave():
        QApplication.sendEvent(ambient, QEvent(QEvent.Type.Leave))

    def _step_initial():
        ambient.set_state("idle")
        ambient.show()
        ambient.raise_()

    def _step_expand():
        _hover_enter()

    def _step_chat():
        app._open_chat()
        apply_brand_icon(app._chat_window, tray_icon=app._tray)

    def _step_workbench():
        app._open_workbench()
        apply_brand_icon(app._workbench, tray_icon=app._tray)

    def _step_idle():
        if app._chat_window is not None:
            app._chat_window.hide()
        if app._workbench is not None:
            app._workbench.hide()
        ambient.set_state("idle")
        _hover_leave()
        ambient.raise_()

    steps = [
        ("01_initial_idle", _step_initial, lambda: ambient, 450),
        ("02_ambient_expanded", _step_expand, lambda: ambient, 900),
        ("03_ide_chat_open", _step_chat, lambda: app._chat_window, 650),
        ("04_workbench_open", _step_workbench, lambda: app._workbench, 650),
        ("05_idle", _step_idle, lambda: ambient, 950),
        ("06_thinking", lambda: ambient.set_state("thinking"), lambda: ambient, 550),
        ("07_acting", lambda: ambient.set_state("acting"), lambda: ambient, 550),
        ("08_approval", lambda: ambient.set_state("approval"), lambda: ambient, 550),
        ("09_controlled_error",
         lambda: ambient.set_state("error", "E3 controlled local error"), lambda: ambient, 550),
        ("10_recovered_idle", lambda: ambient.set_state("idle"), lambda: ambient, 550),
    ]
    cursor = {"i": 0}

    def _finish_sequence():
        _write_json_atomic(out_dir / "e3_sequence_complete.json", {
            "ok": True, "steps": len(steps), "time_unix": time.time(),
        })
        QTimer.singleShot(150, lambda: app._tray.act_quit.trigger() if app._tray else app.stop())

    def _run_current():
        if cursor["i"] >= len(steps):
            _finish_sequence()
            return
        name, action, target_fn, settle_ms = steps[cursor["i"]]
        cursor["i"] += 1
        try:
            action()
            target_fn().raise_()
        except Exception as exc:
            _write_json_atomic(out_dir / f"ready_{name}.json", {
                "name": name, "action_error": f"{type(exc).__name__}: {exc}",
            })
            QTimer.singleShot(200, _run_current)
            return

        def _emit_ready():
            try:
                apply_brand_icon(app._qapp, tray_icon=app._tray)
                target = target_fn()
                w, h = target.width(), target.height()
                info = _widget_info(target)
                info["w"], info["h"] = w, h
                chat_logo = getattr(app._chat_window, "_brand_orb", None)
                wb_logo = getattr(app._workbench, "_brand_mark", None)
                visible_windows = []
                for tw in QApplication.instance().topLevelWidgets():
                    if tw.isVisible() and tw.isWindow():
                        visible_windows.append(_widget_info(tw))
                payload = {
                    "name": name,
                    "time_unix": time.time(),
                    "state": ambient.state(),
                    "ui_state": ambient._ui_state,
                    "ambient_size": [ambient.width(), ambient.height()],
                    "target": info,
                    "windows": visible_windows,
                    "icon": {
                        **icons,
                        "app_icon_is_null": bool(app._qapp.windowIcon().isNull()),
                        "app_icon_matches_brand": bool(matches_fn(app._qapp.windowIcon())),
                    },
                    "tray": {
                        "visible": bool(app._tray and app._tray.isVisible()),
                        "icon_null": bool(app._tray.icon().isNull()) if app._tray else True,
                    },
                    "ide_logo": ({
                        "class": type(chat_logo).__name__,
                        "visible": bool(chat_logo.isVisible()),
                        "w": chat_logo.width(), "h": chat_logo.height(),
                    } if chat_logo is not None else None),
                    "workbench_logo": ({
                        "class": type(wb_logo).__name__,
                        "visible": bool(wb_logo.isVisible()),
                        "w": wb_logo.width(), "h": wb_logo.height(),
                    } if wb_logo is not None else None),
                    "brand_diagnostics": brand_diagnostics(),
                }
                _write_json_atomic(out_dir / f"ready_{name}.json", payload)
            except Exception as exc:
                _write_json_atomic(out_dir / f"ready_{name}.json", {
                    "name": name, "payload_error": f"{type(exc).__name__}: {exc}",
                })

            done_flag = out_dir / f"done_{name}.flag"
            started = time.monotonic()

            def _poll_done():
                if done_flag.exists() or (time.monotonic() - started) > 25.0:
                    poll_timer.stop()
                    if (time.monotonic() - started) > 25.0:
                        (out_dir / f"timeout_{name}.flag").write_text("timeout", encoding="utf-8")
                    _run_current()

            poll_timer = QTimer(ambient)
            poll_timer.setInterval(100)
            poll_timer.timeout.connect(_poll_done)
            poll_timer.start()

        QTimer.singleShot(int(settle_ms), _emit_ready)

    QTimer.singleShot(0, _run_current)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Rivulet 统一 Debug 启动与诊断")
    ap.add_argument("--diagnose-only", action="store_true", help="只输出启动诊断，不启动 GUI")
    ap.add_argument("--check", action="store_true", help="严格检查入口一致性，失败返回非零")
    ap.add_argument("--report", default=None, help="诊断/验收 JSON 报告输出路径")
    ap.add_argument("--report-dir", default=None, help="验收输出目录（录屏/GIF/截图/报告）")
    ap.add_argument("--offline", action="store_true", help="离线验收模式：安装零出站离线守卫")
    ap.add_argument("--daemon-workspace", default=None, help="连接指定 daemon 工作区")
    ap.add_argument("--duration", type=float, default=0.0,
                    help=">0 时实机录屏指定秒数（最少 10s 若用于验收）后自动优雅退出；0 为正常交互运行")
    ap.add_argument("--submit-demo", action="store_true", help="录屏期间提交离线演示任务以验证状态切换")
    ap.add_argument("--strict-source", action=argparse.BooleanOptionalAction, default=True,
                    help="真实启动前强制校验 rivulet 模块来自本仓库源码树（默认开启）")
    ap.add_argument("--e3-sequence", action="store_true",
                    help="品牌回归验收：按文件握手执行展开/IDE/状态/错误恢复序列后经托盘优雅退出")
    args = ap.parse_args(argv)

    # 保证无论从哪个 cwd 启动，Debug 加载的都是本仓库源码而非陈旧 site-packages 副本
    if str(REPO_ROOT) not in sys.path[:2]:
        sys.path.insert(0, str(REPO_ROOT))
    for p in list(sys.path):
        try:
            same = Path(p).resolve() == REPO_ROOT
        except OSError:
            same = False
        if same and p != str(REPO_ROOT):
            sys.path.remove(p)
            sys.path.insert(0, str(REPO_ROOT))

    # 让本进程派生的子进程（如 daemon）也继承当前仓库源码路径而非旧 editable 目标
    try:
        pp_parts = [str(REPO_ROOT)]
        for part in os.environ.get("PYTHONPATH", "").split(os.pathsep):
            if part and Path(part).resolve() != REPO_ROOT:
                pp_parts.append(part)
        os.environ["PYTHONPATH"] = os.pathsep.join(pp_parts)
    except Exception:
        os.environ["PYTHONPATH"] = str(REPO_ROOT)

    os.environ.setdefault("QT_QPA_PLATFORM", "windows")
    pre_guard = _module_source_guard()
    if pre_guard["ok"] or not args.strict_source:
        diag = collect_diagnostics()
    else:
        # 未通过模块来源守卫时不导入外部 rivulet.desktop.app 代码
        diag = {
            "python_executable": sys.executable,
            "cwd": os.getcwd(),
            "rivulet_file": (pre_guard["modules"].get("rivulet") or {}).get("__file__"),
            "git_head_sha": "",
            "entry_consistency_ok": False,
            "strict_source_ok": False,
            "module_source_guard": pre_guard,
        }
    print(json.dumps({"diagnostics": {
        "python": diag["python_executable"], "cwd": diag["cwd"],
        "rivulet_file": diag["rivulet_file"], "git_head": diag["git_head_sha"],
        "entry_consistency_ok": diag["entry_consistency_ok"],
        "module_source_ok": diag.get("strict_source_ok", False),
    }}, ensure_ascii=True), flush=True)

    if args.diagnose_only or args.check:
        strict_ok = diag.get("strict_source_ok", False) or not args.strict_source
        ok = diag["entry_consistency_ok"] and strict_ok
        if args.report:
            Path(args.report).parent.mkdir(parents=True, exist_ok=True)
            Path(args.report).write_text(json.dumps(diag, ensure_ascii=False, indent=2), encoding="utf-8")
        if not ok and not diag.get("module_source_guard", {}).get("ok", True):
            print(json.dumps({"error": "module_source_guard_failed",
                              "module_source_guard": diag["module_source_guard"]}, ensure_ascii=True),
                  file=sys.stderr, flush=True)
        return 0 if ok else 1

    if args.strict_source and not diag.get("strict_source_ok", False):
        err_payload = {"error": "module_source_guard_failed", "strict_source": True,
                       "module_source_guard": diag.get("module_source_guard"),
                       "remediation": _remediation_text()}
        print(json.dumps(err_payload, ensure_ascii=True), file=sys.stderr, flush=True)
        if args.report:
            diag["error"] = "module_source_guard_failed"
            Path(args.report).parent.mkdir(parents=True, exist_ok=True)
            Path(args.report).write_text(json.dumps(diag, ensure_ascii=False, indent=2), encoding="utf-8")
        return 4
    if not diag.get("brand_icon", {}).get("ok"):
        print(json.dumps({"error": "brand_icon_invalid", "brand_icon": diag.get("brand_icon")},
                         ensure_ascii=True), file=sys.stderr, flush=True)
        return 5

    guard_snapshot = None
    if args.offline:
        from tests.offline_guard import ensure_session_guard, snapshot
        ensure_session_guard()
        guard_snapshot = snapshot

    out_dir = Path(args.report_dir).resolve() if args.report_dir else None
    if out_dir:
        out_dir.mkdir(parents=True, exist_ok=True)
    diag["offline_guard_active"] = bool(args.offline)
    diag["daemon_workspace"] = args.daemon_workspace

    from PySide6.QtCore import QEvent, QObject, QTimer
    from PySide6.QtGui import QIcon
    from PySide6.QtWidgets import QApplication, QWidget
    from rivulet.desktop import app as desktop_app
    from rivulet.desktop.brand import (
        apply_brand_icon, brand_diagnostics, brand_icon_paths, write_brand_diagnostic,
    )

    # 提前创建 QApplication 并在任何窗口/托盘创建前应用品牌图标
    if QApplication.instance() is None:
        try:
            from rivulet.desktop.workspace_host import register_workspace_scheme
            register_workspace_scheme()
        except Exception:
            pass
    qapp = QApplication.instance() or QApplication(sys.argv)
    early_brand = apply_brand_icon(qapp)
    diag["early_brand_apply"] = early_brand
    write_brand_diagnostic("debug_start", extra={
        "entry_consistency_ok": diag["entry_consistency_ok"],
        "strict_source_ok": diag.get("strict_source_ok"),
        "early_brand_ok": early_brand.get("ok"),
        "offline": bool(args.offline),
    })

    brand_ico_path = brand_icon_paths()["ico"]

    state: dict = {"rc": None, "error": None, "exit_logged": False}
    orig_setup = desktop_app.DesktopApp._setup

    def _log_exit_once():
        if not state["exit_logged"]:
            state["exit_logged"] = True
            try:
                write_brand_diagnostic("debug_exit", extra={
                    "entry_returncode": state["rc"],
                    "had_error": state["error"] is not None,
                })
            except Exception:
                pass

    def _matches_brand_icon(icon) -> bool:
        try:
            if icon is None or icon.isNull():
                return False
            from PySide6.QtGui import QImage
            a = icon.pixmap(64, 64).toImage().convertToFormat(QImage.Format.Format_RGBA8888)
            b = QIcon(brand_ico_path).pixmap(64, 64).toImage().convertToFormat(QImage.Format.Format_RGBA8888)
            return bool(a == b)
        except Exception:
            return False

    class _BrandWindowFilter(QObject):
        def eventFilter(self, watched, event):
            try:
                if event.type() == QEvent.Type.Show and isinstance(watched, QWidget) and watched.isWindow():
                    if watched.windowIcon().isNull():
                        watched.setWindowIcon(QIcon(brand_ico_path))
            except Exception:
                pass
            return False

    _brand_filter = _BrandWindowFilter(qapp)
    qapp.installEventFilter(_brand_filter)

    def hooked_setup(self):
        orig_setup(self)
        apply_brand_icon(self._qapp, tray_icon=self._tray)
        if self._ambient is not None:
            apply_brand_icon(self._ambient, tray_icon=self._tray)
        for w in (self._workbench, self._chat_window, self._settings):
            if w is not None:
                apply_brand_icon(w)
        QTimer.singleShot(0, lambda: after_ready(self))

    def after_ready(app):
        ambient = app._ambient
        apply_brand_icon(app, tray_icon=app._tray)
        diag["runtime_ui"] = {
            "ambient_class": type(ambient).__qualname__,
            "ambient_module": type(ambient).__module__,
            "orb_class": type(ambient._orb).__qualname__,
            "orb_module": type(ambient._orb).__module__,
            "initial_state": ambient.state(),
            "tray_visible": bool(app._tray and app._tray.isVisible()),
            "tray_icon_null": bool(app._tray.icon().isNull()) if app._tray else True,
            "app_icon_null": bool(app._qapp.windowIcon().isNull()),
            "window_icon_matches_brand": _matches_brand_icon(ambient.windowIcon()),
            "qt_platform_name": app._qapp.platformName(),
        }
        expected_ok = (type(ambient).__name__ == "AmbientWindow"
                       and type(ambient._orb).__name__ == "FluidOrbWidget")
        diag["organic_flow_runtime_verified"] = expected_ok
        diag["brand_diagnostics_after_setup"] = brand_diagnostics()
        diag["guard_snapshot_initial"] = guard_snapshot() if guard_snapshot else None
        _write_outputs(diag, out_dir, args.report, write_report=True)
        if not expected_ok:
            print("[debug] 桌面角色类型与 Qt 流体角色不一致，停止启动。", file=sys.stderr)
            app.stop()
            return

        if args.e3_sequence:
            _run_e3_brand_sequence(app, out_dir or Path.cwd(), _matches_brand_icon)
            return

        if args.duration <= 0:
            return  # 正常交互 Debug：窗口保持打开直到用户正常退出

        import time
        from PIL import Image  # noqa: F401
        from PySide6.QtCore import QEvent, QEventLoop, QPointF, QRect
        from PySide6.QtGui import QEnterEvent
        from PySide6.QtWidgets import QApplication
        from rivulet.desktop.models import TaskDraft

        target = max(10.5, float(args.duration)) if args.offline else float(args.duration)
        t0 = time.monotonic()
        frames, timeline = [], []
        hovered = left = submitted = False
        interval = 150

        def pump(ms):
            loop = QEventLoop()
            QTimer.singleShot(int(ms), loop.quit)
            loop.exec()

        screen = app._qapp.primaryScreen()
        avail = screen.availableGeometry()
        while True:
            el = time.monotonic() - t0
            if el >= target:
                break
            if not hovered and el >= 2.5:
                lc = QPointF(ambient.width() / 2.0, ambient.height() / 2.0)
                gc = QPointF(ambient.mapToGlobal(ambient.rect().center()))
                QApplication.sendEvent(ambient, QEnterEvent(lc, lc, gc))
                hovered = True
            if args.submit_demo and not submitted and el >= 5.0:
                app._on_submit(TaskDraft(text="离线 Debug 复验：状态切换", mode="auto"))
                submitted = True
            if hovered and not left and el >= 9.8:
                QApplication.sendEvent(ambient, QEvent(QEvent.Type.Leave))
                left = True
            pump(interval)
            rect = QRect(ambient.mapToGlobal(ambient.rect().topLeft()),
                         ambient.size()).adjusted(-26, -26, 26, 26)
            safe = rect & avail
            im = screen.grabWindow(0, safe.x(), safe.y(), safe.width(), safe.height()).toImage()
            from PySide6.QtGui import QImage
            im_rgba = im.convertToFormat(QImage.Format.Format_RGBA8888)
            pil = Image.frombytes("RGBA", (im_rgba.width(), im_rgba.height()), bytes(im_rgba.bits()))
            frames.append(pil.convert("RGB"))
            if out_dir and not (out_dir / "debug-default.png").exists() and el >= 1.0:
                pil.save(str(out_dir / "debug-default.png"))
            if out_dir and not (out_dir / "debug-hover.png").exists() and el >= 4.0:
                pil.save(str(out_dir / "debug-hover.png"))
            timeline.append({"t_s": round(time.monotonic() - t0, 3), "state": ambient.state(),
                             "w": ambient.width(), "ui_state": ambient._ui_state})

        if out_dir and frames:
            frames[0].save(str(out_dir / "debug-realtime.gif"), save_all=True,
                           append_images=frames[1:], duration=interval, loop=0)
            frames[-1].save(str(out_dir / "debug-final.png"))
        diag["recording"] = {
            "wall_seconds": round(time.monotonic() - t0, 3),
            "frames": len(frames),
            "states_observed": sorted({x["state"] for x in timeline}),
            "timeline": timeline,
        }
        diag["guard_snapshot_final"] = guard_snapshot() if guard_snapshot else None
        _write_outputs(diag, out_dir, args.report, write_report=True)
        app.stop()

    desktop_app.DesktopApp._setup = hooked_setup
    try:
        from rivulet.entry import main as entry_main
        entry_args = ["desktop", "--qt"]
        if args.daemon_workspace:
            entry_args += ["--daemon-workspace", str(args.daemon_workspace)]
        rc = entry_main(entry_args)
        state["rc"] = rc
    except Exception:
        import traceback
        state["error"] = traceback.format_exc()
        traceback.print_exc()
    finally:
        _log_exit_once()

    diag["entry_returncode"] = state["rc"]
    diag["error"] = state["error"]
    _write_outputs(diag, out_dir, args.report, write_report=True)
    if state["error"] is not None:
        return 2
    if not diag.get("runtime_ui") or not diag.get("organic_flow_runtime_verified"):
        return 3
    return int(state["rc"] or 0)


if __name__ == "__main__":
    raise SystemExit(main())
