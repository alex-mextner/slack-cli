"""An interrupt stops the run once, where stopping is safe; it can never cut a cleanup short."""
from __future__ import annotations

import signal
import unittest

from slack_cli.operator_interrupts import INTERRUPTS, Interrupted, routed


class InterruptDelivery(unittest.TestCase):
    def test_a_hangup_is_ignored_while_term_and_int_still_stop_the_run(self):
        numbers = (signal.SIGHUP, signal.SIGTERM, signal.SIGINT)
        before = {number: signal.getsignal(number) for number in numbers}
        for number in (signal.SIGTERM, signal.SIGINT):
            with routed():
                signal.raise_signal(signal.SIGHUP)
                with self.assertRaises(Interrupted):
                    with INTERRUPTS.waiting():
                        signal.raise_signal(number)
        self.assertEqual({number: signal.getsignal(number) for number in numbers}, before)

    def test_an_interrupt_between_waits_is_delivered_at_the_next_wait_not_lost(self):
        with routed():
            signal.raise_signal(signal.SIGINT)  # a restore or a receipt is in progress: no raise
            with self.assertRaises(Interrupted):
                with INTERRUPTS.waiting():
                    self.fail("the wait started although the operator had asked to stop")

    def test_only_the_first_interrupt_is_delivered(self):
        with routed():
            with self.assertRaises(Interrupted):
                with INTERRUPTS.waiting():
                    signal.raise_signal(signal.SIGINT)
            # The cleanup that follows waits too, and is hit by a second and a third Ctrl+C.
            with INTERRUPTS.waiting():
                signal.raise_signal(signal.SIGINT)
                signal.raise_signal(signal.SIGTERM)
            signal.raise_signal(signal.SIGINT)

    def test_the_interrupt_passes_through_the_retry_loops_of_a_wait(self):
        def retrying():
            while True:
                try:
                    signal.raise_signal(signal.SIGINT)
                except (OSError, ValueError):
                    continue
                except Exception:
                    continue

        with routed():
            with self.assertRaises(Interrupted):
                with INTERRUPTS.waiting():
                    retrying()

    def test_a_signal_outside_the_run_is_never_swallowed(self):
        # No run is routing signals here, so the interpreter's own handler stays in charge.
        with self.assertRaises(KeyboardInterrupt):
            signal.raise_signal(signal.SIGINT)


if __name__ == "__main__":
    unittest.main()
