"""Unit tests for Hyprland Wayland visual backend."""
from __future__ import annotations

import json
import os
import unittest
from unittest import mock
from unittest.mock import MagicMock

from computer_controller.platforms.linux.hyprland import (
    HyprlandVisualNative,
    create_linux_visual_native,
)


class HyprlandVisualNativeTests(unittest.TestCase):
    def test_fails_closed_on_x11_session(self) -> None:
        native = HyprlandVisualNative(env={"XDG_SESSION_TYPE": "x11"})
        self.assertEqual(native.capabilities().reason, "wayland_session_required")

    def test_create_selects_hyprland_when_tools_ok(self) -> None:
        monitors = [
            {
                "name": "eDP-1",
                "x": 0,
                "y": 0,
                "width": 1920,
                "height": 1080,
                "scale": 1.0,
                "focused": True,
            }
        ]
        clients = [
            {
                "address": "0xdeadbeef",
                "at": [10, 20],
                "size": [400, 300],
                "title": "term",
                "class": "kitty",
                "pid": 99,
                "mapped": True,
                "hidden": False,
                "floating": False,
                "active": True,
                "focused": True,
            }
        ]

        def runner(args, **kwargs):
            cmd = list(args)
            if cmd[:2] == ["hyprctl", "version"]:
                return MagicMock(stdout="Hyprland 0.39\n")
            if cmd[:2] == ["hyprctl", "monitors"]:
                return MagicMock(stdout=json.dumps(monitors))
            if cmd[:2] == ["hyprctl", "clients"]:
                return MagicMock(stdout=json.dumps(clients))
            if cmd[:2] == ["hyprctl", "cursorpos"]:
                return MagicMock(stdout="5,6")
            raise AssertionError(cmd)

        env = {
            "XDG_SESSION_TYPE": "wayland",
            "WAYLAND_DISPLAY": "wayland-1",
            "XDG_RUNTIME_DIR": "/run/user/1000",
            "HYPRLAND_INSTANCE_SIGNATURE": "sig",
            "PATH": os.environ["PATH"],
        }

        with mock.patch(
            "computer_controller.platforms.linux.hyprland.shutil.which",
            side_effect=lambda name, path=None: f"/usr/bin/{name}"
            if name in {"grim", "hyprctl", "ydotool", "wtype"}
            else None,
        ), mock.patch(
            "computer_controller.platforms.linux.hyprland.subprocess.run",
            side_effect=runner,
        ):
            native = create_linux_visual_native(env=env)
        self.assertIsInstance(native, HyprlandVisualNative)
        roots = native.enumerate_roots(
            absolute_deadline_monotonic_ns=10**18,
            include_transient=False,
            pid=None,
        )
        self.assertEqual(roots[0].app_name, "kitty")


if __name__ == "__main__":
    unittest.main()
