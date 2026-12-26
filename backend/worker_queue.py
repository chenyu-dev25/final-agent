"""Bound active CLI processes without limiting stored sessions or choosing an Agent."""
import os
import threading


def capacity():
    # Leave headroom for the desktop and local Router. This limits processes, not sessions.
    return min(8, max(2, (os.cpu_count() or 4) // 2))


def overlaps(a, b):
    return os.path.commonpath((a, b)) in (a, b)


class WorkerQueue:
    def __init__(self, limit=None):
        self.limit = limit or capacity()
        self.lock = threading.Lock()
        self.running = set()
        self.pending = []

    def submit(self, workspace, callback):
        path = os.path.normcase(os.path.realpath(workspace))
        if os.sys.platform == "darwin":
            path = path.casefold()
        with self.lock:
            self.pending.append((path, callback))
            self._launch_ready()

    def _launch_ready(self):
        # Older conflicts keep their place, independent directories can bypass them.
        blocked = set(self.running)
        for path, callback in list(self.pending):
            if len(self.running) >= self.limit:
                break
            if not any(overlaps(path, other) for other in blocked):
                self.pending.remove((path, callback))
                self.running.add(path)
                threading.Thread(target=self._run, args=(path, callback),
                                 name="fa-worker", daemon=True).start()
            blocked.add(path)

    def _run(self, path, callback):
        try:
            callback()
        finally:
            with self.lock:
                self.running.remove(path)
                self._launch_ready()
