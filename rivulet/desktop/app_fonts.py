"""E07：应用内合法字体注册（QFontDatabase，不修改系统字体）。

使用经用户批准的同源 Noto Sans CJK SC（与 Adobe Source Han Sans SC 同源，
SIL OFL 1.1，许可见 ``rivulet/assets/fonts/OFL-1.1.txt``）：
* 仅通过 ``QFontDatabase.addApplicationFont`` 在应用进程内注册；
* 不写入 Windows Fonts、不修改注册表、不安装系统字体；
* 校验 ``QFontInfo`` 实际解析及中文/数字/标点/混合英文/代码字形覆盖。
"""
from __future__ import annotations

from pathlib import Path
from typing import List, Optional

FONT_DIR = Path(__file__).resolve().parent.parent / "assets" / "fonts"
BUNDLED_FONT = FONT_DIR / "NotoSansCJK-Regular.ttc"
LICENSE_FILE = FONT_DIR / "OFL-1.1.txt"
PRIMARY_FAMILY = "Noto Sans CJK SC"
FALLBACK_FAMILY = "Source Han Sans SC"
COVERAGE_SAMPLE = "中文测试 0123456789 ，。！？：； mixed English / print('hello')"

_CACHED: Optional[dict] = None


def register_app_fonts() -> dict:
    """在应用内注册打包字体并返回实际解析/覆盖信息；重复调用返回缓存。"""
    global _CACHED
    if _CACHED is not None:
        return dict(_CACHED)
    info = {
        "bundled": BUNDLED_FONT.exists(),
        "font_path": str(BUNDLED_FONT),
        "license_path": str(LICENSE_FILE),
        "license": "SIL OFL 1.1",
        "system_modified": False,
        "registration": "QFontDatabase.addApplicationFont",
        "registered_families": [],
        "requested": PRIMARY_FAMILY,
        "resolved": "",
        "glyph_missing": [],
        "ok": False,
    }
    try:
        from PySide6.QtGui import QFont, QFontDatabase, QFontInfo, QFontMetrics

        app = None
        from PySide6.QtWidgets import QApplication
        if QApplication.instance() is None:
            app = QApplication([])
        families: List[str] = []
        if BUNDLED_FONT.exists():
            ids = QFontDatabase.addApplicationFont(str(BUNDLED_FONT))
            if isinstance(ids, int):
                ids = [ids]
            for fid in (ids or []):
                if fid >= 0:
                    families.extend(str(x) for x in QFontDatabase.applicationFontFamilies(fid))
        info["registered_families"] = sorted(set(families))
        target = PRIMARY_FAMILY if PRIMARY_FAMILY in families else (
            FALLBACK_FAMILY if FALLBACK_FAMILY in families else PRIMARY_FAMILY)
        resolved = str(QFontInfo(QFont(target)).family())
        info["resolved"] = resolved
        fm = QFontMetrics(QFont(target, 14))
        missing = [ch for ch in COVERAGE_SAMPLE
                   if not ch.isspace() and not fm.inFontUcs4(ord(ch))]
        info["glyph_missing"] = missing
        info["coverage_sample"] = COVERAGE_SAMPLE
        resolved_ok = ("noto sans cjk" in resolved.lower()
                       or "source han" in resolved.lower() or "思源" in resolved)
        info["ok"] = bool(BUNDLED_FONT.exists() and resolved_ok and families and not missing)
        del app
    except Exception as e:
        info["error"] = f"{type(e).__name__}: {e}"
    _CACHED = info
    return dict(info)


def font_family_css() -> str:
    """QSS 字体栈：优先应用内注册字体，回退系统字体仅作兜底。"""
    return (f'"{PRIMARY_FAMILY}", "{FALLBACK_FAMILY}", '
            '"Microsoft YaHei", "Segoe UI", sans-serif')
