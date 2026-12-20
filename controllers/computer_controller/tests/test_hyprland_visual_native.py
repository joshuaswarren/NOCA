"""Unit tests for Hyprland Wayland visual backend."""
from __future__ import annotations

import json
import os
import struct
import unittest
import zlib
from pathlib import Path
from unittest import mock
from unittest.mock import MagicMock

from computer_controller.contracts.scalars import MouseButton
from computer_controller.platforms.linux.hyprland import (
    HyprlandUnavailable,
    HyprlandVisualNative,
    create_linux_visual_native,
)
from computer_controller.services.input_controller import (
    _LinuxYdotoolWtypeBackend,
    _SubmissionState,
)


def _png_bytes(width: int, height: int) -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        body = tag + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IEND", b"")


WAYLAND_ENV = {
    "XDG_SESSION_TYPE": "wayland",
    "WAYLAND_DISPLAY": "wayland-1",
    "XDG_RUNTIME_DIR": "/run/user/1000",
    "HYPRLAND_INSTANCE_SIGNATURE": "sig",
    "PATH": os.environ["PATH"],
}

MONITORS = [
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

CLIENTS = [
    {
        "address": "0xaaa",
        "at": [0, 0],
        "size": [1920, 1080],
        "title": "desktop",
        "class": "desktop",
        "pid": 1,
        "mapped": True,
        "hidden": False,
        "floating": False,
        "active": False,
        "focused": False,
    },
    {
        "address": "0xbbb",
        "at": [100, 100],
        "size": [800, 600],
        "title": "term",
        "class": "kitty",
        "pid": 42,
        "mapped": True,
        "hidden": False,
        "floating": False,
        "active": True,
        "focused": True,
    },
    {
        "address": "0xccc",
        "at": [400, 300],
        "size": [300, 200],
        "title": "popup",
        "class": "wofi",
        "pid": 43,
        "mapped": True,
        "hidden": False,
        "floating": True,
        "active": False,
        "focused": False,
    },
]


def _tools_ok(name, path=None):
    return f"/usr/bin/{name}" if name in {"grim", "hyprctl", "ydotool", "wtype"} else None


def _hypr_runner(clients=None, monitors=None, active=None, cursor="5,6"):
    clients = CLIENTS if clients is None else clients
    monitors = MONITORS if monitors is None else monitors
    active = active if active is not None else clients[1]

    def runner(args, **kwargs):
        cmd = list(args)
        if cmd[:2] == ["hyprctl", "version"]:
            return MagicMock(stdout="Hyprland 0.39\n")
        if cmd[:2] == ["hyprctl", "monitors"]:
            return MagicMock(stdout=json.dumps(monitors))
        if cmd[:2] == ["hyprctl", "clients"]:
            return MagicMock(stdout=json.dumps(clients))
        if cmd[:2] == ["hyprctl", "cursorpos"]:
            return MagicMock(stdout=cursor)
        if cmd[:2] == ["hyprctl", "activewindow"]:
            return MagicMock(stdout=json.dumps(active))
        if cmd[0] == "grim":
            geo = cmd[2]
            scale = float(cmd[cmd.index("-s") + 1]) if "-s" in cmd else 1.0
            _, size = geo.split(" ", 1)
            w, h = (int(v) for v in size.replace("x", ",").split(","))
            Path(cmd[-1]).write_bytes(_png_bytes(round(w * scale), round(h * scale)))
            return MagicMock(stdout="")
        raise AssertionError(cmd)

    return runner


def _native(runner=None, env=None, **kwargs):
    merged = dict(WAYLAND_ENV)
    if env:
        merged.update(env)
    with mock.patch(
        "computer_controller.platforms.linux.hyprland.shutil.which",
        side_effect=_tools_ok,
    ):
        return HyprlandVisualNative(
            env=merged,
            runner=runner or _hypr_runner(),
            **kwargs,
        )


class HyprlandVisualNativeTests(unittest.TestCase):
    def test_fails_closed_on_x11_session(self) -> None:
        native = HyprlandVisualNative(env={"XDG_SESSION_TYPE": "x11"})
        self.assertEqual(native.capabilities().reason, "wayland_session_required")

    def test_create_selects_hyprland_when_tools_ok(self) -> None:
        native = _native()
        roots = native.enumerate_roots(
            absolute_deadline_monotonic_ns=10**18,
            include_transient=False,
            pid=None,
        )
        tiled = [root for root in roots if root.app_name == "kitty"]
        self.assertEqual(len(tiled), 1)
        self.assertEqual(tiled[0].pid, 42)

    def test_create_falls_back_without_hyprland(self) -> None:
        env = dict(WAYLAND_ENV)
        with mock.patch(
            "computer_controller.platforms.linux.hyprland.shutil.which",
            side_effect=lambda name, path=None: None,
        ):
            native = create_linux_visual_native(env=env)
        self.assertNotIsInstance(native, HyprlandVisualNative)

    def test_missing_tool_fails_closed(self) -> None:
        def which(name, path=None):
            return None if name == "grim" else f"/usr/bin/{name}"

        with mock.patch(
            "computer_controller.platforms.linux.hyprland.shutil.which",
            side_effect=which,
        ):
            native = HyprlandVisualNative(env=dict(WAYLAND_ENV), runner=_hypr_runner())
        snap = native.capabilities()
        self.assertFalse(snap.capture_ready)
        self.assertEqual(snap.reason, "hyprland_toolchain_unavailable")
        self.assertEqual(snap.platform_details["missing_tool"], "grim")

    def test_non_linux_fails_closed(self) -> None:
        with mock.patch(
            "computer_controller.platforms.linux.hyprland.platform.system",
            return_value="Darwin",
        ):
            native = _native()
        self.assertEqual(native.capabilities().reason, "non_linux_platform")

    def test_closed_provider_refuses_work(self) -> None:
        native = _native()
        native.close()
        with self.assertRaises(HyprlandUnavailable):
            native.enumerate_roots(
                absolute_deadline_monotonic_ns=10**18,
                include_transient=False,
                pid=None,
            )
        self.assertEqual(native.capabilities().reason, "hyprland_closed")

    def test_deadline_exceeded(self) -> None:
        native = _native()
        with self.assertRaises(HyprlandUnavailable) as ctx:
            native.screen_geometry(absolute_deadline_monotonic_ns=1)
        self.assertEqual(ctx.exception.reason, "native_deadline_exceeded")

    def test_screen_geometry_multi_monitor(self) -> None:
        monitors = [
            MONITORS[0],
            {
                "name": "DP-1",
                "x": 1920,
                "y": 0,
                "width": 2560,
                "height": 1440,
                "scale": 2.0,
                "transform": 0,
                "focused": False,
            },
        ]
        native = _native(runner=_hypr_runner(monitors=monitors))
        geometry = native.screen_geometry(absolute_deadline_monotonic_ns=10**18)
        self.assertEqual(geometry.virtual_bounds.width, 3200)
        self.assertEqual(geometry.virtual_bounds.height, 1080)
        self.assertEqual(len(geometry.displays), 2)
        primary = next(d for d in geometry.displays if d.primary)
        self.assertEqual(primary.display_id, "eDP-1")
        self.assertEqual(primary.scale, 1.0)
        scaled = next(d for d in geometry.displays if d.display_id == "DP-1")
        self.assertEqual(scaled.bounds.width, 1280)
        self.assertEqual(scaled.bounds.height, 720)
        self.assertEqual(scaled.scale, 2.0)

    def test_screen_geometry_rotated_monitor(self) -> None:
        monitors = [
            MONITORS[0],
            {
                "name": "DP-1",
                "x": 1920,
                "y": 0,
                "width": 2560,
                "height": 1440,
                "scale": 2.0,
                "transform": 1,
                "focused": False,
            },
        ]
        native = _native(runner=_hypr_runner(monitors=monitors))
        geometry = native.screen_geometry(absolute_deadline_monotonic_ns=10**18)
        rotated = next(d for d in geometry.displays if d.display_id == "DP-1")
        self.assertEqual(rotated.bounds.width, 720)
        self.assertEqual(rotated.bounds.height, 1280)
        self.assertEqual(geometry.virtual_bounds.width, 2640)
        self.assertEqual(geometry.virtual_bounds.height, 1280)

    def test_cursor_position(self) -> None:
        native = _native(runner=_hypr_runner(cursor="123,456"))
        self.assertEqual(
            native.cursor_position(absolute_deadline_monotonic_ns=10**18),
            (123, 456),
        )


class HyprlandCaptureTests(unittest.TestCase):
    def test_capture_full_virtual_bounds(self) -> None:
        native = _native()
        capture = native.capture(
            absolute_deadline_monotonic_ns=10**18,
            media_type="image/png",
        )
        self.assertEqual(capture.media_type, "image/png")
        self.assertEqual(capture.bounds.width, 1920)
        self.assertEqual(capture.bounds.height, 1080)
        self.assertEqual(capture.cursor_position, (5, 6))
        self.assertEqual(capture.focused_window.app_name, "kitty")

    def test_capture_display_id_bounds(self) -> None:
        monitors = [
            MONITORS[0],
            {
                "name": "DP-1",
                "x": 1920,
                "y": 0,
                "width": 2560,
                "height": 1440,
                "scale": 1.0,
                "focused": False,
            },
        ]
        grim_geos = []

        def runner(args, **kwargs):
            if list(args)[0] == "grim":
                grim_geos.append(list(args)[2])
            return _hypr_runner(monitors=monitors)(args, **kwargs)

        native = _native(runner=runner)
        capture = native.capture(
            absolute_deadline_monotonic_ns=10**18,
            media_type="image/png",
            display_id="DP-1",
        )
        self.assertEqual(capture.display_id, "DP-1")
        self.assertEqual(capture.bounds.x, 1920)
        self.assertEqual(grim_geos, ["1920,0 2560x1440"])

    def test_capture_display_scale_matches_png_pixels(self) -> None:
        monitors = [
            MONITORS[0],
            {
                "name": "DP-1",
                "x": 1920,
                "y": 0,
                "width": 2560,
                "height": 1440,
                "scale": 2.0,
                "transform": 0,
                "focused": False,
            },
        ]
        grim_args = []

        def runner(args, **kwargs):
            if list(args)[0] == "grim":
                grim_args.append(list(args))
            return _hypr_runner(monitors=monitors)(args, **kwargs)

        native = _native(runner=runner)
        capture = native.capture(
            absolute_deadline_monotonic_ns=10**18,
            media_type="image/png",
            display_id="DP-1",
        )
        self.assertEqual(capture.bounds.width, 1280)
        self.assertEqual(capture.bounds.height, 720)
        self.assertEqual(capture.scale, 2.0)
        self.assertEqual(grim_args[0][grim_args[0].index("-s") + 1], "2")
        pixel_w, pixel_h = struct.unpack(">II", capture.image_bytes[16:24])
        self.assertEqual((pixel_w, pixel_h), (2560, 1440))

    def test_capture_full_desktop_uses_greatest_scale(self) -> None:
        monitors = [
            MONITORS[0],
            {
                "name": "DP-1",
                "x": 1920,
                "y": 0,
                "width": 2560,
                "height": 1440,
                "scale": 2.0,
                "transform": 0,
                "focused": False,
            },
        ]
        grim_args = []

        def runner(args, **kwargs):
            if list(args)[0] == "grim":
                grim_args.append(list(args))
            return _hypr_runner(monitors=monitors)(args, **kwargs)

        native = _native(runner=runner)
        capture = native.capture(
            absolute_deadline_monotonic_ns=10**18,
            media_type="image/png",
        )
        self.assertEqual(capture.bounds.width, 3200)
        self.assertEqual(capture.bounds.height, 1080)
        self.assertEqual(capture.scale, 2.0)
        self.assertEqual(grim_args[0][grim_args[0].index("-s") + 1], "2")
        pixel_w, pixel_h = struct.unpack(">II", capture.image_bytes[16:24])
        self.assertEqual((pixel_w, pixel_h), (6400, 2160))

    def test_capture_unknown_display_fails(self) -> None:
        native = _native()
        with self.assertRaises(HyprlandUnavailable) as ctx:
            native.capture(
                absolute_deadline_monotonic_ns=10**18,
                media_type="image/png",
                display_id="NOPE-9",
            )
        self.assertEqual(ctx.exception.reason, "display_not_found")

    def test_capture_surface_id_bounds(self) -> None:
        grim_geos = []

        def runner(args, **kwargs):
            if list(args)[0] == "grim":
                grim_geos.append(list(args)[2])
            return _hypr_runner()(args, **kwargs)

        native = _native(runner=runner)
        # 0xbbb -> surface id 3003
        surface_id = HyprlandVisualNative.window_surface_id("hypr:window:3003")
        self.assertEqual(surface_id, 3003)
        capture = native.capture(
            absolute_deadline_monotonic_ns=10**18,
            media_type="image/png",
            surface_id=surface_id,
        )
        # 0xbbb -> surface id used by the fixture client
        self.assertEqual(capture.bounds.x, 100)
        self.assertEqual(capture.bounds.y, 100)
        self.assertEqual(capture.bounds.width, 800)

    def test_capture_surface_not_found_fails(self) -> None:
        native = _native()
        with self.assertRaises(HyprlandUnavailable) as ctx:
            native.capture(
                absolute_deadline_monotonic_ns=10**18,
                media_type="image/png",
                surface_id=999999,
            )
        self.assertEqual(ctx.exception.reason, "root_not_found")

    def test_capture_grim_focus_uses_activewindow_geometry(self) -> None:
        grim_geos = []

        def runner(args, **kwargs):
            cmd = list(args)
            if cmd[0] == "grim":
                grim_geos.append(cmd[2])
            return _hypr_runner()(args, **kwargs)

        native = _native(runner=runner, env={"NOCA_GRIM_FOCUS": "1"})
        native.capture(
            absolute_deadline_monotonic_ns=10**18,
            media_type="image/png",
        )
        # active window is the kitty client at [100,100] size [800,600]
        self.assertEqual(grim_geos, ["100,100 800x600"])


class HyprlandRootsTests(unittest.TestCase):
    def test_enumerate_roots_filters_hidden_unmapped(self) -> None:
        clients = [
            dict(CLIENTS[1]),
            dict(
                CLIENTS[1],
                address="0xddd",
                title="hidden",
                hidden=True,
            ),
            dict(
                CLIENTS[1],
                address="0xeee",
                title="unmapped",
                mapped=False,
            ),
        ]
        native = _native(runner=_hypr_runner(clients=clients))
        roots = native.enumerate_roots(
            absolute_deadline_monotonic_ns=10**18,
            include_transient=True,
            pid=None,
        )
        self.assertEqual([root.title for root in roots], ["term"])

    def test_enumerate_roots_pid_filter(self) -> None:
        native = _native()
        roots = native.enumerate_roots(
            absolute_deadline_monotonic_ns=10**18,
            include_transient=True,
            pid=43,
        )
        self.assertEqual([root.app_name for root in roots], ["wofi"])

    def test_enumerate_roots_transient_policy(self) -> None:
        native = _native()
        tiled = native.enumerate_roots(
            absolute_deadline_monotonic_ns=10**18,
            include_transient=False,
            pid=None,
        )
        all_roots = native.enumerate_roots(
            absolute_deadline_monotonic_ns=10**18,
            include_transient=True,
            pid=None,
        )
        self.assertNotIn("wofi", [root.app_name for root in tiled])
        self.assertIn("wofi", [root.app_name for root in all_roots])

    def test_enumerate_roots_with_generation(self) -> None:
        native = _native()
        generation, roots = native.enumerate_roots_with_generation(
            absolute_deadline_monotonic_ns=10**18,
            include_transient=False,
            pid=None,
        )
        self.assertEqual(generation, 1)
        self.assertTrue(roots)

    def test_window_surface_id_parse(self) -> None:
        self.assertEqual(
            HyprlandVisualNative.window_surface_id("hypr:window:42"), 42
        )
        self.assertIsNone(HyprlandVisualNative.window_surface_id("x11:window:42"))
        self.assertIsNone(HyprlandVisualNative.window_surface_id("hypr:window:abc"))
        self.assertIsNone(HyprlandVisualNative.window_surface_id("hypr:window:0"))


class HyprlandPreflightOccTests(unittest.TestCase):
    """Observation-bound focus/geometry OCC checks via hyprctl clients JSON."""

    def _surface_id(self, address_hex: str) -> int:
        return int(address_hex.replace("0x", ""), 16) & 0x7FFFFFFF or 1

    def test_preflight_point_inside_target_not_occluded(self) -> None:
        native = _native()
        target = self._surface_id("0xbbb")
        preflight = native.preflight_window(
            absolute_deadline_monotonic_ns=10**18,
            surface_id=target,
            points=((200, 200),),
        )
        hit = preflight.points[0]
        self.assertEqual(hit.hit_surface_id, target)
        self.assertFalse(hit.occluded)
        self.assertEqual(preflight.active_surface_id, target)
        self.assertEqual(preflight.focus_surface_id, target)

    def test_preflight_occluded_by_topmost_window(self) -> None:
        # wofi popup floats over the kitty term; a point inside both must
        # report the popup as the hit and mark the term occluded.
        native = _native()
        term = self._surface_id("0xbbb")
        popup = self._surface_id("0xccc")
        # point (450, 350) is inside kitty [100,100 800x600] and wofi [400,300 300x200]
        preflight = native.preflight_window(
            absolute_deadline_monotonic_ns=10**18,
            surface_id=term,
            points=((450, 350),),
        )
        hit = preflight.points[0]
        self.assertEqual(hit.hit_surface_id, popup)
        self.assertTrue(hit.occluded)
        self.assertEqual(hit.occluder_class, "wofi")

    def test_preflight_unoccluded_when_target_on_top(self) -> None:
        native = _native()
        popup = self._surface_id("0xccc")
        preflight = native.preflight_window(
            absolute_deadline_monotonic_ns=10**18,
            surface_id=popup,
            points=((450, 350),),
        )
        hit = preflight.points[0]
        self.assertEqual(hit.hit_surface_id, popup)
        self.assertFalse(hit.occluded)

    def test_preflight_point_outside_all_windows(self) -> None:
        # no fullscreen desktop client in this fixture
        native = _native(runner=_hypr_runner(clients=CLIENTS[1:]))
        target = self._surface_id("0xbbb")
        preflight = native.preflight_window(
            absolute_deadline_monotonic_ns=10**18,
            surface_id=target,
            points=((1900, 1000),),
        )
        hit = preflight.points[0]
        self.assertIsNone(hit.hit_surface_id)
        self.assertFalse(hit.occluded)

    def test_preflight_hidden_and_unmapped_never_hit(self) -> None:
        clients = [
            dict(
                CLIENTS[1],
                address="0xbbb",
                at=[0, 0],
                size=[1920, 1080],
                hidden=True,
            ),
            dict(
                CLIENTS[1],
                address="0xfff",
                at=[0, 0],
                size=[1920, 1080],
                mapped=False,
            ),
        ]
        native = _native(runner=_hypr_runner(clients=clients))
        target = self._surface_id("0xbbb")
        preflight = native.preflight_window(
            absolute_deadline_monotonic_ns=10**18,
            surface_id=target,
            points=((500, 500),),
        )
        # hidden/unmapped clients are excluded from the hit stack entirely
        self.assertIsNone(preflight.points[0].hit_surface_id)

    def test_preflight_root_bounds_match_client_geometry(self) -> None:
        native = _native()
        target = self._surface_id("0xbbb")
        preflight = native.preflight_window(
            absolute_deadline_monotonic_ns=10**18,
            surface_id=target,
            points=((100, 100),),
        )
        self.assertIsNotNone(preflight.root)
        self.assertEqual(preflight.root.bounds.x, 100)
        self.assertEqual(preflight.root.bounds.y, 100)
        self.assertEqual(preflight.root.bounds.width, 800)
        self.assertEqual(preflight.root.bounds.height, 600)

    def test_preflight_unknown_surface_still_reports_points(self) -> None:
        native = _native()
        preflight = native.preflight_window(
            absolute_deadline_monotonic_ns=10**18,
            surface_id=424242,
            points=((200, 200),),
        )
        self.assertIsNone(preflight.root)
        self.assertEqual(preflight.points[0].hit_surface_id, self._surface_id("0xbbb"))


class YdotoolWtypeBackendTests(unittest.TestCase):
    def _backend(self):
        return _LinuxYdotoolWtypeBackend()

    def _run(self, backend, method, *args):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(list(cmd))
            return MagicMock(returncode=0)

        with mock.patch(
            "computer_controller.services.input_controller.subprocess.run",
            side_effect=fake_run,
        ):
            result = getattr(backend, method)(*args)
        return result, calls

    def test_pointer_and_button_masks(self) -> None:
        backend = self._backend()
        result, calls = self._run(backend, "move", 640, 480)
        self.assertEqual(result, _SubmissionState.SUBMITTED)
        self.assertEqual(calls, [["ydotool", "mousemove", "--absolute", "640", "480"]])

        result, calls = self._run(backend, "button_down", MouseButton.LEFT)
        self.assertEqual(result, _SubmissionState.SUBMITTED)
        self.assertEqual(calls, [["ydotool", "click", "0x40"]])

        result, calls = self._run(backend, "button_up", MouseButton.RIGHT)
        self.assertEqual(calls, [["ydotool", "click", "0x81"]])

    def test_key_down_up_use_evdev_hold_codes(self) -> None:
        backend = self._backend()
        result, calls = self._run(backend, "key_down", "ctrl")
        self.assertEqual(result, _SubmissionState.SUBMITTED)
        self.assertEqual(calls, [["ydotool", "key", "29:1"]])

        result, calls = self._run(backend, "key_up", "Ctrl")
        self.assertEqual(calls, [["ydotool", "key", "29:0"]])

        result, calls = self._run(backend, "key_down", "shift")
        self.assertEqual(calls, [["ydotool", "key", "42:1"]])

        result, calls = self._run(backend, "key_down", "a")
        self.assertEqual(calls, [["ydotool", "key", "30:1"]])

        result, calls = self._run(backend, "key_down", "enter")
        self.assertEqual(calls, [["ydotool", "key", "28:1"]])

        result, calls = self._run(backend, "key_down", "F5")
        self.assertEqual(calls, [["ydotool", "key", "63:1"]])

        result, calls = self._run(backend, "key_down", "left")
        self.assertEqual(calls, [["ydotool", "key", "105:1"]])

    def test_unmapped_key_not_submitted(self) -> None:
        backend = self._backend()
        result, calls = self._run(backend, "key_down", "f13ish-nope")
        self.assertEqual(result, _SubmissionState.NOT_SUBMITTED)
        self.assertEqual(calls, [])
        self.assertFalse(
            backend.supports("hold_key", keys=("not-a-key",))
        )
        self.assertTrue(backend.supports("hold_key", keys=("ctrl", "shift")))
        self.assertTrue(backend.supports("key_press", keys=("a",)))
        self.assertTrue(backend.supports("hotkey", keys=("ctrl", "alt", "delete")))

    def test_text_uses_wtype_literal_separator(self) -> None:
        backend = self._backend()
        result, calls = self._run(backend, "text_down", ord("-"))
        self.assertEqual(result, _SubmissionState.SUBMITTED)
        self.assertEqual(calls, [["wtype", "--", "-"]])
        result, calls = self._run(backend, "text_down", ord("é"))
        self.assertEqual(calls, [["wtype", "--", "é"]])
        result, calls = self._run(backend, "text_up", ord("x"))
        self.assertEqual(result, _SubmissionState.SUBMITTED)
        self.assertEqual(calls, [])

    def test_scroll_unsupported(self) -> None:
        backend = self._backend()
        self.assertFalse(backend.supports("scroll"))
        result = getattr(backend, "scroll")(3, horizontal=False)
        self.assertEqual(result, _SubmissionState.NOT_SUBMITTED)

    def test_probe_requires_wayland_and_socket(self) -> None:
        backend = self._backend()
        with mock.patch.dict(
            os.environ,
            {
                "XDG_SESSION_TYPE": "x11",
                "WAYLAND_DISPLAY": "",
                "YDOTOOL_SOCKET": "",
            },
            clear=False,
        ), mock.patch(
            "computer_controller.services.input_controller.shutil.which",
            side_effect=lambda name: f"/usr/bin/{name}",
        ), mock.patch(
            "computer_controller.services.input_controller.os.path.exists",
            return_value=True,
        ):
            self.assertFalse(backend.probe())

        with mock.patch.dict(
            os.environ,
            {
                "XDG_SESSION_TYPE": "wayland",
                "WAYLAND_DISPLAY": "wayland-1",
                "XDG_RUNTIME_DIR": "/nonexistent-noca-test-dir",
                "YDOTOOL_SOCKET": "",
            },
            clear=False,
        ), mock.patch(
            "computer_controller.services.input_controller.shutil.which",
            side_effect=lambda name: f"/usr/bin/{name}",
        ), mock.patch(
            "computer_controller.services.input_controller.os.path.exists",
            return_value=False,
        ):
            self.assertFalse(backend.probe())


if __name__ == "__main__":
    unittest.main()
