#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import statistics
import subprocess
import sys
import time

from computer_controller.platforms.linux.cua_skydrift_loop import (
    HyprlandWarmSession,
    SafetySeverity,
    SafetyVerdict,
    run_streamed_primitive,
)
from computer_controller.platforms.linux.hyprland import create_linux_visual_native


def _grim_preflight() -> None:
    # shortcut: stale ssh grim hangs block screencopy; kill before bench
    subprocess.run(['pkill', '-9', '-x', 'grim'], check=False)


def main() -> int:
    _grim_preflight()
    env = dict(os.environ)
    env.setdefault('NOCA_GRIM_TIMEOUT_SEC', '25')
    env.setdefault('NOCA_GRIM_FOCUS', '1')  # full 3200x1600 grim hangs on jwm1 ssh path
    native = create_linux_visual_native(env=env)
    cap = native.capabilities()
    if not cap.capture_ready:
        print(json.dumps({"error": "capture_not_ready", "reason": cap.reason}))
        return 1
    session = HyprlandWarmSession(native=native)
    deadline_ns = time.monotonic_ns() + 60_000_000_000
    session.push_frame_if_changed(deadline_ns=deadline_ns)
    warm2 = session.push_frame_if_changed(deadline_ns=deadline_ns)
    cx, cy = native.cursor_position(deadline_ns)
    trials = []
    for _ in range(5):
        t0 = time.monotonic_ns()
        t_cap = time.monotonic_ns()
        frame = session.push_frame_if_changed(deadline_ns=deadline_ns)
        capture_wall_ms = (time.monotonic_ns() - t_cap) / 1e6
        line = json.dumps(
            {
                "type": "move",
                "x": cx,
                "y": cy,
                "ground_capture_monotonic_ns": frame.captured_monotonic_ns,
                "ground_frame_seq": frame.seq,
            }
        )
        result, trace = run_streamed_primitive(
            session,
            line,
            deadline_ns=deadline_ns,
            frame=frame,
            neural_gate=lambda a: SafetyVerdict(SafetySeverity.ALLOW, "neural-skip"),
        )
        trace.capture_ms = capture_wall_ms
        trials.append(
            {
                "result": result,
                "latency": trace.as_dict(),
                "capture_wall_ms": capture_wall_ms,
                "wall_ms": (time.monotonic_ns() - t0) / 1e6,
            }
        )
    totals = [t["latency"]["total_ms"] for t in trials]
    captures = [t["capture_wall_ms"] for t in trials]
    dispatch_ok = [t for t in trials if t["result"].get("status") == "ok"]
    report = {
        "host": os.environ.get("HOSTNAME", "unknown"),
        "provider": getattr(native, "provider", "?"),
        "warm_duplicate_skip": not warm2.pushed,
        "grim_focus": env.get("NOCA_GRIM_FOCUS"),
        "trials": trials,
        "median_total_ms": statistics.median(totals),
        "median_capture_ms": statistics.median(captures),
        "max_total_ms": max(totals),
        "dispatch_ok_count": len(dispatch_ok),
        "under_1s_capture": all(x < 1000 for x in captures),
        "under_1s_total": all(x < 1000 for x in totals),
        "note": "vision_prefill_ms/decode_ms=0; ydotoold must run on user seat for dispatch_ok",
    }
    print(json.dumps(report, indent=2))
    exit_code = 0 if report["under_1s_capture"] else 2
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
