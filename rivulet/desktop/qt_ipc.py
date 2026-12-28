"""Run blocking IPC off the Qt thread and deliver results on the owner thread."""
from concurrent.futures import ThreadPoolExecutor
from PySide6.QtCore import QObject, Signal, Slot, Qt

_READS = ThreadPoolExecutor(max_workers=3, thread_name_prefix="rivulet-ipc-read")
_CONTROL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="rivulet-ipc-control")


class QtIpc(QObject):
    completed = Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._pending = {}
        self._closed = False
        self.completed.connect(self._deliver, Qt.ConnectionType.QueuedConnection)

    def submit(self, key, work, callback, *, control=False, context=None):
        """Called on the GUI thread. A key has at most one outstanding request."""
        if self._closed or key in self._pending:
            return False
        token = object()
        self._pending[key] = (token, callback, context)
        future = ( _CONTROL if control else _READS ).submit(work)

        def done(f):
            try:
                value, error = f.result(), None
            except Exception as exc:
                value, error = None, exc
            try:
                self.completed.emit((key, token, value, error))
            except RuntimeError:
                pass  # QObject was destroyed while IPC was in flight.
        future.add_done_callback(done)
        return True

    @Slot(object)
    def _deliver(self, packet):
        key, token, value, error = packet
        pending = self._pending.get(key)
        if self._closed or not pending or pending[0] is not token:
            return
        del self._pending[key]
        pending[1](value, error, pending[2])

    def close(self):
        self._closed = True
        self._pending.clear()
