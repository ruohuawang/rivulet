# -*- mode: python ; coding: utf-8 -*-
import os
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files

# Conda-forge Python loads C-extension dependencies (expat, sqlite3, bz2, lzma,
# libffi, zlib) from <prefix>/Library/bin, which is not on PATH when the build
# runs from a venv. Ship them explicitly so the frozen app starts.
def _runtime_dlls():
    names = ('libexpat.dll', 'sqlite3.dll', 'libbz2.dll', 'liblzma.dll',
             'ffi-8.dll', 'ffi-7.dll', 'zlib1.dll')
    out = []
    seen = set()
    for prefix in (sys.base_prefix, sys.prefix):
        lib_bin = Path(prefix) / 'Library' / 'bin'
        for name in names:
            cand = lib_bin / name
            if cand.is_file() and name not in seen:
                seen.add(name)
                out.append((str(cand), '.'))
    return out

# UI Automation's generated typelib wrapper depends on the Windows SDK and
# comtypes version on the build machine. Generate and collect that wrapper.
from comtypes.client import GetModule
uia_module = GetModule('UIAutomationCore.dll')
uia_imports = [uia_module.__name__, uia_module.__wrapper_module__.__name__]

datas = []
# Ship runtime resources only. Evaluation outputs and the independently
# installed Canvas assets may contain private development material.
def is_runtime_resource(item):
    destination = item[1].replace('\\', '/')
    return (destination in {'rivulet', 'rivulet/desktop', 'rivulet/desktop/assets',
                            'rivulet/assets/fonts', 'rivulet/oaf'}
            and not str(item[0]).lower().endswith(('.md', '.toml')))

datas += [
    item for item in collect_data_files('rivulet')
    if is_runtime_resource(item)
]


a = Analysis(
    ['scripts/windows_entry.py'],
    pathex=[],
    binaries=_runtime_dlls(),
    datas=datas,
    hiddenimports=[
        'rivulet.stream.daemon_main', 'rivulet.desktop.app', 'rivulet.canvas.manager',
        'rivulet.desktop.shortcut', 'rivulet.integrations.dsh_background',
        'rivulet.vision.background', 'rivulet.vision.background_helper',
        'rivulet.integrations.teach_native', 'comtypes.client',
        'rivulet.desktop.native_composition', 'rivulet.integrations.hybrid',
        'rivulet.integrations.hybrid.service', 'rivulet.integrations.hybrid.browser',
        'rivulet.integrations.hybrid.browser_session', 'rivulet.integrations.hybrid.teach',
        'rivulet.integrations.hybrid.skills', 'rivulet.integrations.hybrid.recovery',
        'rivulet.integrations.hybrid.authorization', 'rivulet.integrations.hybrid.observation',
        'rivulet.vision.browser_adapter',
        'pyautogui', 'pyperclip',
    ] + uia_imports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['torch', 'tensorflow', 'matplotlib', 'scipy', 'pandas', 'pytest'],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='Rivulet',
    icon=str(__import__('pathlib').Path(SPECPATH) / 'rivulet' / 'desktop' / 'assets' / 'rivulet.ico'),
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name='Rivulet',
)
