"""Local, read-only UI Automation worker. The parent receives plain JSON values."""
from __future__ import annotations

import json
import sys
from contextlib import redirect_stdout
from dataclasses import asdict

from rivulet.vision.uia_context import _ComtypesUIABackend, _PywinautoUIABackend


def main():
    backend = None
    with redirect_stdout(sys.stderr):
        for factory in (_ComtypesUIABackend, _PywinautoUIABackend):
            try:
                backend = factory()
                break
            except Exception:
                continue
    try:
        for line in sys.stdin:
            result = None
            try:
                method, args = json.loads(line)
                if backend and method in {"element_for_handle", "element_for_point", "focused_element"}:
                    with redirect_stdout(sys.stderr):
                        value = getattr(backend, method)(*args)
                    if value is not None:
                        result = asdict(value)
            except Exception:
                pass
            print(json.dumps(result, ensure_ascii=True), flush=True)
    finally:
        backend = None


if __name__ == "__main__":
    main()
