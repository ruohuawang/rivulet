"""扩展示例 2：自定义 SurfaceComponent 节点（无需修改核心代码）。

注册一个只读的「构建信息」展示组件；其渲染数据通过 JSON Pointer 绑定读取，
不接受原始 HTML/JS/外部 URL；卸载后核心仍可运行。
"""
from __future__ import annotations

from pathlib import Path

from rivulet.always_on.extensions import (
    PROTOCOL_VERSION, ExtensionRecord, ExtensionRegistry,
)
from rivulet.always_on.surface import resolve_pointer, validate_surface


class BuildInfoRenderer:
    """返回受限 Surface 组件定义（Text/Metric 白名单内组合）。"""

    COMPONENT = "Metric"

    def render(self, label: str, pointer: str, data: dict) -> dict:
        value = resolve_pointer(data, pointer)
        return {"id": "metric-ext", "type": self.COMPONENT,
                "props": {"label": label, "value": str(value)},
                "children": [], "bindings": {"value": pointer}}

    def surface(self, label: str, pointer: str, data: dict) -> dict:
        doc = {
            "version": "rivulet.surface.v1", "surface_id": "ext-build-info",
            "revision": 1, "root_id": "metric-ext",
            "components": [self.render(label, pointer, data)], "data": data,
        }
        return validate_surface(doc, registered_actions=set())


def register(registry: ExtensionRegistry, *, origin: str) -> ExtensionRecord:
    rec = ExtensionRecord(
        name="custom_build_info_node", kind="SurfaceComponent", version="1.0.0",
        schema={"label": "string", "pointer": "string"},
        permissions=["surface.render"],
        load=lambda: BuildInfoRenderer(),
        unload=lambda: None,
        protocol=PROTOCOL_VERSION, origin=str(Path(origin).resolve()),
    )
    registry.register(rec, trusted=True)
    return rec
