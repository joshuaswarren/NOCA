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


if __name__ == "__main__":
    unittest.main()
