"""Windows emergency stop hotkey for the CUA daemon.

The user can press Ctrl+Alt+Shift+F12 even when Rivulet has no focused window.
Registration can fail when another program owns the chord. Callers must report
that failure and continue to provide their normal stop controls.
"""
from __future__ import annotations

import ctypes
import os
import threading
import logging

_lock = threading.Lock()
_worker = None
_thread_id = 0
_paused = threading.Event()


def is_paused() -> bool:
    return _paused.is_set()


def start(callback) -> bool:
    global _worker, _thread_id
    if os.name != "nt":
        return False
    with _lock:
        if _worker is not None and _worker.is_alive():
            return True
        ready = threading.Event()
        registered = [False]

        def listen():
            global _thread_id
            from ctypes import wintypes
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            msg = wintypes.MSG()
            try:
                _thread_id = kernel32.GetCurrentThreadId()
                # Create the message queue before announcing readiness.
                user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)
                registered[0] = bool(user32.RegisterHotKey(None, 0x5249, 0x4000 | 0x0001 | 0x0002 | 0x0004, 0x7B))
                ready.set()
                if not registered[0]:
                    return
                while True:
                    result = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                    if result <= 0:
                        break
                    if msg.message == 0x0312 and msg.wParam == 0x5249:
                        if _paused.is_set():
                            _paused.clear()
                            logging.getLogger(__name__).info("CUA emergency stop released by user")
                            continue
                        _paused.set()
                        try:
                            callback()
                        except Exception:
                            logging.getLogger(__name__).exception("CUA emergency stop callback failed")
                        finally:
                            from rivulet.vision.act import release_held_keys
                            release_held_keys()
            finally:
                if registered[0]:
                    user32.UnregisterHotKey(None, 0x5249)
                _thread_id = 0
                ready.set()

        _worker = threading.Thread(target=listen, name="rivulet-cua-emergency-hotkey", daemon=True)
        _worker.start()
        ready.wait(2.0)
        return registered[0]


def stop() -> None:
    global _worker
    with _lock:
        worker, thread_id = _worker, _thread_id
        if thread_id and os.name == "nt":
            ctypes.windll.user32.PostThreadMessageW(thread_id, 0x0012, 0, 0)
    if worker and worker is not threading.current_thread():
        worker.join(timeout=2.0)
    with _lock:
        if _worker is worker and (worker is None or not worker.is_alive()):
            _worker = None
            _paused.clear()
