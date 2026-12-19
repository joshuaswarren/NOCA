"""Skydive/Skydrift-style real-time CUA loop on linux-hyprland (workbook #82)."""
from __future__ import annotations

import hashlib
import json
import subprocess
import time
from dataclasses import dataclass
from enum import IntEnum
from typing import Any, Callable, Mapping

from computer_controller.services import input_controller


class SafetySeverity(IntEnum):
    ALLOW = 0
    CONFIRM = 1
    DENY = 2


@dataclass(frozen=True)
class SafetyVerdict:
    severity: SafetySeverity
    rule_id: str
    detail: str = ""


def merge_safety(det: SafetyVerdict, neural: SafetyVerdict | None) -> SafetyVerdict:
    if det.severity == SafetySeverity.DENY:
        return det
    if neural is None:
        return det
    if int(neural.severity) > int(det.severity):
        return SafetyVerdict(neural.severity, neural.rule_id, neural.detail)
    return det


def deterministic_gate(action: Mapping[str, Any]) -> SafetyVerdict:
    if action.get("type") in {"send", "purchase", "delete", "publish"}:
        return SafetyVerdict(SafetySeverity.DENY, "outbound-block", "outbound class")
    if action.get("require_confirm"):
        return SafetyVerdict(SafetySeverity.CONFIRM, "explicit-confirm", "")
    return SafetyVerdict(SafetySeverity.ALLOW, "default-allow", "")


@dataclass
class FramePush:
    seq: int
    captured_monotonic_ns: int
    sha256: str
    byte_len: int
    pushed: bool


@dataclass
class HyprlandWarmSession:
    native: Any
    backend: Any | None = None
    _last_sha: str = ""
    _seq: int = 0
    stale_action_ms: float = 750.0

    def push_frame_if_changed(self, *, deadline_ns: int) -> FramePush:
        img = self.native.capture(
            absolute_deadline_monotonic_ns=deadline_ns,
            media_type="image/png",
        )
        captured_ns = time.monotonic_ns()
        digest = hashlib.sha256(img.image_bytes).hexdigest()
        self._seq += 1
        pushed = digest != self._last_sha
        if pushed:
            self._last_sha = digest
        return FramePush(
            seq=self._seq,
            captured_monotonic_ns=captured_ns,
            sha256=digest,
            byte_len=len(img.image_bytes),
            pushed=pushed,
        )

    def discard_if_stale(
        self, action: Mapping[str, Any], frame: FramePush, *, now_ns: int | None = None
    ) -> str | None:
        now_ns = time.monotonic_ns() if now_ns is None else now_ns
        bound_seq = action.get("ground_frame_seq")
        if bound_seq is not None and int(bound_seq) != frame.seq:
            return "frame_seq_mismatch"
        bound_ns = action.get("ground_capture_monotonic_ns")
        if bound_ns is not None and int(bound_ns) != frame.captured_monotonic_ns:
            return "capture_ts_mismatch"
        max_age_ms = float(action.get("max_capture_age_ms", self.stale_action_ms))
        age_ms = (now_ns - frame.captured_monotonic_ns) / 1_000_000.0
        if age_ms > max_age_ms:
            return f"capture_stale_{age_ms:.0f}ms"
        return None


@dataclass
class StageLatency:
    capture_ms: float = 0.0
    transport_ms: float = 0.0
    vision_prefill_ms: float = 0.0
    decode_ms: float = 0.0
    dispatch_ms: float = 0.0
    stale_discards: int = 0
    wait_to_inject_ms: float = 0.0

    def total_ms(self) -> float:
        return (
            self.capture_ms
            + self.transport_ms
            + self.vision_prefill_ms
            + self.decode_ms
            + self.dispatch_ms
        )

    def as_dict(self) -> dict[str, float | int]:
        return {
            "capture_ms": round(self.capture_ms, 3),
            "transport_ms": round(self.transport_ms, 3),
            "vision_prefill_ms": round(self.vision_prefill_ms, 3),
            "decode_ms": round(self.decode_ms, 3),
            "dispatch_ms": round(self.dispatch_ms, 3),
            "wait_to_inject_ms": round(self.wait_to_inject_ms, 3),
            "total_ms": round(self.total_ms(), 3),
            "stale_discards": self.stale_discards,
        }


def run_streamed_primitive(
    session: HyprlandWarmSession,
    line: str,
    *,
    deadline_ns: int,
    frame: FramePush | None = None,
    neural_gate: Callable[[Mapping[str, Any]], SafetyVerdict | None] | None = None,
    vision_prefill_ms: float = 0.0,
    decode_ms: float = 0.0,
) -> tuple[dict[str, Any], StageLatency]:
    trace = StageLatency()
    t_click = time.monotonic_ns()
    action = json.loads(line)
    merged = merge_safety(
        deterministic_gate(action), neural_gate(action) if neural_gate else None
    )
    if merged.severity == SafetySeverity.DENY:
        return {"status": "blocked", "safety": merged.rule_id}, trace
    if merged.severity == SafetySeverity.CONFIRM:
        return {
            "status": "confirm_required",
            "safety": merged.rule_id,
            "detail": merged.detail,
        }, trace
    t_cap0 = time.monotonic_ns()
    if frame is None:
        frame = session.push_frame_if_changed(deadline_ns=deadline_ns)
    t_cap1 = time.monotonic_ns()
    trace.capture_ms = (t_cap1 - t_cap0) / 1e6
    reason = session.discard_if_stale(action, frame)
    if reason:
        trace.stale_discards = 1
        return {"status": "stale_discard", "reason": reason, "frame_seq": frame.seq}, trace
    trace.wait_to_inject_ms = (time.monotonic_ns() - t_click) / 1e6
    trace.vision_prefill_ms = vision_prefill_ms
    trace.decode_ms = decode_ms
    t_disp0 = time.monotonic_ns()
    typ = action.get("type")
    backend = session.backend or input_controller._LinuxYdotoolWtypeBackend()
    session.backend = backend
    try:
        if typ == "move":
            backend.move(int(action["x"]), int(action["y"]))
        elif typ == "click":
            backend.move(int(action["x"]), int(action["y"]))
            backend.button_down(input_controller.MouseButton.LEFT)
            backend.button_up(input_controller.MouseButton.LEFT)
        else:
            return {"status": "unsupported", "type": typ}, trace
    except (OSError, subprocess.CalledProcessError) as exc:
        trace.dispatch_ms = (time.monotonic_ns() - t_disp0) / 1e6
        return {
            "status": "dispatch_failed",
            "error": type(exc).__name__,
            "detail": str(exc)[:200],
        }, trace
    trace.dispatch_ms = (time.monotonic_ns() - t_disp0) / 1e6
    return {
        "status": "ok",
        "frame_seq": frame.seq,
        "capture_sha256": frame.sha256[:16],
        "pushed": frame.pushed,
        "safety": merged.rule_id,
    }, trace
