"""rivulet.desktop — Organic Flow 桌面入口（Qt AmbientWindow + 流体角色）。"""

__all__ = [
    "ICO_PATH",
    "PNG_PATH",
    "generate_assets",
    "render_orb",
    "render_robot",
    "install_shortcut",
]


def __getattr__(name):  # PEP 562：避免导入包时触发 runpy 双导入告警
    if name in ("ICO_PATH", "PNG_PATH", "generate_assets", "render_orb", "render_robot"):
        from rivulet.desktop import icon
        return getattr(icon, name)
    if name == "install_shortcut":
        from rivulet.desktop.shortcut import install_shortcut
        return install_shortcut
    raise AttributeError(name)
