# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import collect_data_files

datas = []
# Canvas is an independently installed extension. The source tree also
# contains private Design Lab assets, which must never enter a public build.
datas += [
    item for item in collect_data_files('rivulet')
    if not item[1].replace('\\', '/').startswith('rivulet/canvas/static')
]


a = Analysis(
    ['scripts/windows_entry.py'],
    pathex=[],
    binaries=[],
    datas=datas,
    hiddenimports=['rivulet.stream.daemon_main', 'rivulet.desktop.app', 'rivulet.canvas.manager', 'rivulet.desktop.shortcut', 'pyautogui', 'pyperclip'],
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
