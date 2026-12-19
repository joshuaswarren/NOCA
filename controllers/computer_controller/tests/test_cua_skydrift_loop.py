import unittest

from computer_controller.platforms.linux.cua_skydrift_loop import (
    SafetySeverity,
    SafetyVerdict,
    deterministic_gate,
    merge_safety,
)


class MonotonicSafetyTests(unittest.TestCase):
    def test_deterministic_deny_blocks_neural_allow(self) -> None:
        det = deterministic_gate({"type": "send"})
        neural = SafetyVerdict(SafetySeverity.ALLOW, "neural")
        self.assertEqual(merge_safety(det, neural).severity, SafetySeverity.DENY)

    def test_neural_can_only_tighten(self) -> None:
        det = SafetyVerdict(SafetySeverity.ALLOW, "rules")
        neural = SafetyVerdict(SafetySeverity.CONFIRM, "probe")
        self.assertEqual(merge_safety(det, neural).severity, SafetySeverity.CONFIRM)

    def test_confirm_verdict_does_not_execute_backend(self) -> None:
        from computer_controller.platforms.linux.cua_skydrift_loop import (
            HyprlandWarmSession,
            run_streamed_primitive,
        )

        class FailBackend:
            def move(self, x: int, y: int) -> None:
                raise AssertionError(f"backend invoked for confirm action: {x},{y}")

        session = HyprlandWarmSession(native=object(), backend=FailBackend())
        result, _ = run_streamed_primitive(
            session,
            '{"type":"move","x":1,"y":2,"require_confirm":true}',
            deadline_ns=10**18,
        )
        self.assertEqual(result["status"], "confirm_required")
        self.assertEqual(result["safety"], "explicit-confirm")


if __name__ == "__main__":
    unittest.main()
