"""Stopping a server import safely: an interrupt is delivered once, and only where it can be."""
from __future__ import annotations

from contextlib import contextmanager
import signal


class Interrupted(KeyboardInterrupt):
    """The operator asked the run to stop (TERM or INT).

    A KeyboardInterrupt on purpose: unlike an OSError it is not swallowed by the retry
    loops of the code that waits, and the command line already reports it as a stop.
    """

    code = "server_import_interrupted"


class _Interrupts:
    """TERM and INT stop the run once, and only while it waits.

    A signal that lands anywhere else (a restore, a teardown, a receipt being written) is
    remembered and delivered the next time the run waits; after the first delivery later
    ones are ignored. A second Ctrl+C can therefore never cut a cleanup short.
    """

    def __init__(self):
        self.reset()

    def reset(self):
        self.armed = self.pending = self.delivered = False

    def handler(self, number, frame):
        if not self.armed:
            self.pending = True
            return
        self.armed, self.delivered = False, True
        raise Interrupted(Interrupted.code)

    @contextmanager
    def waiting(self):
        """Inside this block the run may be stopped, by a signal from before or during it."""
        if self.pending and not self.delivered:
            self.pending, self.delivered = False, True
            raise Interrupted(Interrupted.code)
        outer, self.armed = self.armed, not self.delivered
        try:
            yield
        finally:
            self.armed = outer and not self.delivered

    def deliver_pending(self):
        """Stop here if the operator asked to stop between waits, before anything starts."""
        with self.waiting():
            pass


INTERRUPTS = _Interrupts()


@contextmanager
def routed():
    """Send TERM and INT through INTERRUPTS. A hung-up terminal (HUP) does not stop the run."""
    numbers = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
    previous = {number: signal.getsignal(number) for number in numbers}
    INTERRUPTS.reset()
    try:
        signal.signal(signal.SIGTERM, INTERRUPTS.handler)
        signal.signal(signal.SIGINT, INTERRUPTS.handler)
        # A dropped SSH session or a closed terminal says nothing about the import. It
        # carries on, restores ChatApp and writes its receipt; only TERM and INT stop it.
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)
        INTERRUPTS.reset()
