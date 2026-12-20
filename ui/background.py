"""Run slow work in the background, so windows stay responsive."""

from __future__ import annotations

import threading
from typing import Any, Callable

from gi.repository import GLib, Gtk


def run_async(work: Callable[[], Any], done: Callable[[Any, str], None]) -> None:
    """Run `work` in a thread, then call `done(result, error)` back on the UI thread.

    `error` is the message if `work` failed, otherwise "".
    """

    def worker() -> None:
        result, error = None, ""
        try:
            result = work()
        except Exception as exc:
            error = str(exc) or type(exc).__name__
        GLib.idle_add(lambda: done(result, error) and False)

    threading.Thread(target=worker, daemon=True).start()


class ProgressDisplay:
    """A progress bar that shows a percentage, or pulses while there is nothing to measure."""

    def __init__(self, bar: Gtk.ProgressBar) -> None:
        self.bar = bar
        self._timer = 0

    def show(self, fraction: float) -> None:
        """Show `fraction` (0 to 1), or pulse if it is negative."""
        if fraction < 0:
            self.bar.set_text("Working…")
            if not self._timer:
                self._timer = GLib.timeout_add(110, self._pulse)
            return
        self.stop()
        fraction = min(1.0, fraction)
        self.bar.set_fraction(fraction)
        self.bar.set_text(f"{int(fraction * 100)}%")

    def _pulse(self) -> bool:
        self.bar.pulse()
        return True

    def stop(self) -> None:
        if self._timer:
            GLib.source_remove(self._timer)
            self._timer = 0
