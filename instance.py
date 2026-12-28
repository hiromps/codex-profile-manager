"""Keep one manager window per data folder. A later launch brings the first one forward."""
import ctypes as c
import hashlib
import os

ALREADY_EXISTS = 183


class Instance:
    """Two named events owned by the first launch. Windows removes them when its process ends."""

    def __init__(self, data):
        self.key = hashlib.sha256(os.path.normcase(data.resolve()).encode()).hexdigest()[:16]
        self.api = c.WinDLL("kernel32", use_last_error=True)
        self.api.CreateEventW.restype = c.c_void_p
        self.show, self.running = self.event("show")
        # Stays set until the next request, so every launch waiting on it gets the answer.
        self.shown, _ = self.event("shown", manual_reset=True)

    def event(self, kind, *, manual_reset=False):
        handle = c.c_void_p(self.api.CreateEventW(None, manual_reset, False, f"Local\\CodexProfileManager-{kind}-{self.key}"))
        return handle, c.get_last_error() == ALREADY_EXISTS

    def ask(self, timeout=10):
        """Ask the running window to show itself. False means it did not answer."""
        # This launch holds the focus right from the user's click. Pass it on.
        c.WinDLL("user32").AllowSetForegroundWindow(-1)
        self.api.ResetEvent(self.shown)
        self.api.SetEvent(self.show)
        return self.api.WaitForSingleObject(self.shown, int(timeout * 1000)) == 0

    def requested(self):
        return self.api.WaitForSingleObject(self.show, 0) == 0

    def confirm(self):
        self.api.SetEvent(self.shown)

    def close(self):
        for handle in (self.show, self.shown):
            self.api.CloseHandle(handle)
