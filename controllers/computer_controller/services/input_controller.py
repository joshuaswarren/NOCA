"""The sole production facade allowed to emit native pointer/keyboard events."""

from __future__ import annotations

import ctypes
import importlib
import subprocess
import shutil
import logging
import math
import os
import platform
import threading
import time
from enum import Enum
from typing import Callable, NamedTuple, Protocol

from computer_controller.contracts.adapters import (
    ADAPTER_DISPATCH_EVENTS_MAX,
    AdapterKeyboardRequest,
    AdapterPointerRequest,
    KeyboardOperation,
    PointerOperation,
)
from computer_controller.contracts.base import UnsetType
from computer_controller.contracts.outcomes import CleanupResult
from computer_controller.contracts.scalars import MouseButton, RoundingRule
from computer_controller.core.physical_input import (
    PhysicalInputSession,
    physical_input_authority,
    resolve_desktop_resource_key,
)
from computer_controller.core.visual_transforms import round_coordinate


logger = logging.getLogger(__name__)


def _round_macos_coordinate(value: float) -> int:
    return round_coordinate(
        value, RoundingRule.NEAREST_HALF_AWAY_FROM_ZERO
    )


class _SubmissionState(str, Enum):
    SUBMITTED = "submitted"
    NOT_SUBMITTED = "not_submitted"
    UNKNOWN = "unknown"


class _InputSubmissionError(RuntimeError):
    """An input event was rejected or has an unknown native outcome."""

    def __init__(self, state: _SubmissionState) -> None:
        super().__init__(f"physical input submission {state.value}")
        self.state = state


class InputExecutionResult(NamedTuple):
    """Non-sensitive execution facts used by compatibility route responses."""

    backend_name: str
    emitted_event_count: int

    @property
    def enhanced_mode(self) -> bool:
        return self.backend_name != "pyautogui"


class InputNativeEvent(NamedTuple):
    kind: str
    ordinal: int
    submitted: bool | None
    timestamp_monotonic_ns: int


class InputExecutionTrace:
    """Non-sensitive facts retained across partial native failures."""

    def __init__(self) -> None:
        self.backend_name: str | None = None
        self.call_started = False
        self.call_returned = False
        self.provider_accepted: bool | None = None
        self.native_error_category: str | None = None
        self.emitted_event_count = 0
        self.emitted_events: list[InputNativeEvent] = []
        self.emitted_events_truncated = False
        self.system_pointer_moved: bool | None = None
        self.final_cursor_position: tuple[int, int] | None = None

    def record_attempt(self, kind: str, submitted: bool | None) -> None:
        event = InputNativeEvent(
            kind=kind,
            ordinal=self.emitted_event_count,
            submitted=submitted,
            timestamp_monotonic_ns=max(1, time.monotonic_ns()),
        )
        self.emitted_event_count += 1
        if len(self.emitted_events) < ADAPTER_DISPATCH_EVENTS_MAX:
            self.emitted_events.append(event)
            return
        self.emitted_events_truncated = True
        self.emitted_events[-1] = event

    def begin(self, backend_name: str) -> None:
        if self.backend_name is None:
            self.backend_name = backend_name
        self.call_started = True

    def record(
        self,
        *,
        kind: str,
        state: _SubmissionState,
        pointer_position: tuple[int, int] | None = None,
    ) -> None:
        submitted = {
            _SubmissionState.SUBMITTED: True,
            _SubmissionState.NOT_SUBMITTED: False,
            _SubmissionState.UNKNOWN: None,
        }[state]
        self.record_attempt(kind, submitted)
        if state == _SubmissionState.UNKNOWN:
            self.native_error_category = "native_submission_unknown"
        if state == _SubmissionState.SUBMITTED and pointer_position is not None:
            self.system_pointer_moved = True
            self.final_cursor_position = pointer_position

    def fail(self, state: _SubmissionState) -> None:
        if state == _SubmissionState.NOT_SUBMITTED:
            self.call_returned = True
            self.provider_accepted = False
            self.native_error_category = "native_submission_rejected"
        else:
            self.call_returned = False
            self.provider_accepted = None
            self.native_error_category = "native_submission_unknown"

    def complete(self) -> None:
        self.call_returned = True
        self.provider_accepted = True
        self.native_error_category = None


class _InputBackend(Protocol):
    name: str
    scroll_button_pairs: bool
    supports_unicode_text: bool

    def probe(self) -> bool: ...

    def supports(
        self,
        operation: str,
        *,
        keys: tuple[str, ...] = (),
        text: str | None = None,
    ) -> bool: ...

    def screen_size(self) -> tuple[int, int]: ...

    def pointer_position(self) -> tuple[int, int]: ...

    def move(self, x: int, y: int) -> _SubmissionState: ...

    def button_down(self, button: MouseButton) -> _SubmissionState: ...

    def button_up(self, button: MouseButton) -> _SubmissionState: ...

    def scroll(self, amount: int, *, horizontal: bool) -> _SubmissionState: ...

    def scroll_button(
        self,
        direction: int,
        *,
        horizontal: bool,
        pressed: bool,
    ) -> _SubmissionState: ...

    def key_down(self, key: str) -> _SubmissionState: ...

    def key_up(self, key: str) -> _SubmissionState: ...

    def text_down(self, utf16_unit: int) -> _SubmissionState: ...

    def text_up(self, utf16_unit: int) -> _SubmissionState: ...


class _BaseBackend:
    scroll_button_pairs = False
    supports_unicode_text = False

    def probe(self) -> bool:
        return True

    def supports(
        self,
        operation: str,
        *,
        keys: tuple[str, ...] = (),
        text: str | None = None,
    ) -> bool:
        del operation, keys, text
        return True

    def screen_size(self) -> tuple[int, int]:
        raise RuntimeError("screen geometry is unavailable from this backend")

    def pointer_position(self) -> tuple[int, int]:
        raise RuntimeError("pointer position is unavailable from this backend")

    def scroll(self, amount: int, *, horizontal: bool) -> _SubmissionState:
        del amount, horizontal
        return _SubmissionState.NOT_SUBMITTED

    def scroll_button(
        self,
        direction: int,
        *,
        horizontal: bool,
        pressed: bool,
    ) -> _SubmissionState:
        del direction, horizontal, pressed
        return _SubmissionState.NOT_SUBMITTED

    def key_down(self, key: str) -> _SubmissionState:
        del key
        return _SubmissionState.NOT_SUBMITTED

    def key_up(self, key: str) -> _SubmissionState:
        del key
        return _SubmissionState.NOT_SUBMITTED

    def text_down(self, utf16_unit: int) -> _SubmissionState:
        del utf16_unit
        return _SubmissionState.NOT_SUBMITTED

    def text_up(self, utf16_unit: int) -> _SubmissionState:
        del utf16_unit
        return _SubmissionState.NOT_SUBMITTED


class _PyAutoGUIBackend(_BaseBackend):
    name = "pyautogui"

    def __init__(self, module=None) -> None:
        self._module = module or importlib.import_module("pyautogui")

    def screen_size(self) -> tuple[int, int]:
        size = self._module.size()
        return int(size[0]), int(size[1])

    def pointer_position(self) -> tuple[int, int]:
        point = self._module.position()
        return int(point[0]), int(point[1])

    def move(self, x: int, y: int) -> _SubmissionState:
        self._module.moveTo(x, y, duration=0)
        return _SubmissionState.SUBMITTED

    def button_down(self, button: MouseButton) -> _SubmissionState:
        self._module.mouseDown(button=button.value)
        return _SubmissionState.SUBMITTED

    def button_up(self, button: MouseButton) -> _SubmissionState:
        self._module.mouseUp(button=button.value)
        return _SubmissionState.SUBMITTED

    def scroll(self, amount: int, *, horizontal: bool) -> _SubmissionState:
        if horizontal:
            emitter = getattr(self._module, "hscroll", None)
            if emitter is None:
                return _SubmissionState.NOT_SUBMITTED
            emitter(amount)
        else:
            self._module.scroll(amount)
        return _SubmissionState.SUBMITTED

    def key_down(self, key: str) -> _SubmissionState:
        self._module.keyDown(key)
        return _SubmissionState.SUBMITTED

    def key_up(self, key: str) -> _SubmissionState:
        self._module.keyUp(key)
        return _SubmissionState.SUBMITTED


_INPUT_MOUSE = 0
_INPUT_KEYBOARD = 1
_KEYEVENTF_EXTENDEDKEY = 0x0001
_KEYEVENTF_KEYUP = 0x0002
_KEYEVENTF_UNICODE = 0x0004
_KEYEVENTF_SCANCODE = 0x0008
_MOUSEEVENTF_MOVE = 0x0001
_MOUSEEVENTF_LEFTDOWN = 0x0002
_MOUSEEVENTF_LEFTUP = 0x0004
_MOUSEEVENTF_RIGHTDOWN = 0x0008
_MOUSEEVENTF_RIGHTUP = 0x0010
_MOUSEEVENTF_MIDDLEDOWN = 0x0020
_MOUSEEVENTF_MIDDLEUP = 0x0040
_MOUSEEVENTF_WHEEL = 0x0800
_MOUSEEVENTF_HWHEEL = 0x1000
_MOUSEEVENTF_VIRTUALDESK = 0x4000
_MOUSEEVENTF_ABSOLUTE = 0x8000
_WHEEL_DELTA = 120
_SM_XVIRTUALSCREEN = 76
_SM_YVIRTUALSCREEN = 77
_SM_CXVIRTUALSCREEN = 78
_SM_CYVIRTUALSCREEN = 79


class _KeyBdInput(ctypes.Structure):
    _fields_ = [
        ("wVk", ctypes.c_uint16),
        ("wScan", ctypes.c_uint16),
        ("dwFlags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("dwExtraInfo", ctypes.c_void_p),
    ]


class _MouseInput(ctypes.Structure):
    _fields_ = [
        ("dx", ctypes.c_long),
        ("dy", ctypes.c_long),
        ("mouseData", ctypes.c_uint32),
        ("dwFlags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("dwExtraInfo", ctypes.c_void_p),
    ]


class _HardwareInput(ctypes.Structure):
    _fields_ = [
        ("uMsg", ctypes.c_uint32),
        ("wParamL", ctypes.c_uint16),
        ("wParamH", ctypes.c_uint16),
    ]


class _InputUnion(ctypes.Union):
    _fields_ = [
        ("ki", _KeyBdInput),
        ("mi", _MouseInput),
        ("hi", _HardwareInput),
    ]


class _Input(ctypes.Structure):
    _anonymous_ = ("value",)
    _fields_ = [("type", ctypes.c_uint32), ("value", _InputUnion)]


_WINDOWS_VK_CODES = {
    "enter": 0x0D,
    "return": 0x0D,
    "space": 0x20,
    "tab": 0x09,
    "backspace": 0x08,
    "delete": 0x2E,
    "esc": 0x1B,
    "escape": 0x1B,
    "shift": 0x10,
    "ctrl": 0xA2,
    "control": 0xA2,
    "alt": 0xA4,
    "win": 0x5B,
    "command": 0x5B,
    "cmd": 0x5B,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    "home": 0x24,
    "end": 0x23,
    "pageup": 0x21,
    "pagedown": 0x22,
    "insert": 0x2D,
    "capslock": 0x14,
    "numlock": 0x90,
    **{f"f{index}": 0x6F + index for index in range(1, 13)},
}
_WINDOWS_CANONICAL_VK_NAMES: dict[int, str] = {}
for _windows_key_name, _windows_virtual_key in _WINDOWS_VK_CODES.items():
    _WINDOWS_CANONICAL_VK_NAMES.setdefault(
        _windows_virtual_key,
        _windows_key_name,
    )
del _windows_key_name, _windows_virtual_key


def _canonical_windows_key(key: str) -> str:
    normalized = key.lower()
    virtual_key = _WINDOWS_VK_CODES.get(normalized)
    if virtual_key is None:
        return normalized
    return _WINDOWS_CANONICAL_VK_NAMES[virtual_key]


_WINDOWS_EXTENDED_KEYS = {
    "command",
    "cmd",
    "delete",
    "down",
    "end",
    "home",
    "insert",
    "left",
    "pagedown",
    "pageup",
    "right",
    "up",
    "win",
}


class _WindowsSendInputBackend(_BaseBackend):
    name = "sendinput"
    supports_unicode_text = True

    def __init__(self, *, user32=None, send_input=None) -> None:
        if user32 is None:
            if platform.system() != "Windows":
                raise RuntimeError("SendInput is available only on Windows")
            user32 = ctypes.WinDLL("user32", use_last_error=True)
        self._user32 = user32
        self._send_input = send_input or getattr(user32, "SendInput")
        try:
            self._send_input.argtypes = [
                ctypes.c_uint,
                ctypes.POINTER(_Input),
                ctypes.c_int,
            ]
            self._send_input.restype = ctypes.c_uint
        except (AttributeError, TypeError):
            pass

    def probe(self) -> bool:
        return (
            callable(self._send_input)
            and callable(getattr(self._user32, "MapVirtualKeyW", None))
            and callable(getattr(self._user32, "GetSystemMetrics", None))
        )

    @staticmethod
    def _virtual_key(key: str) -> int | None:
        normalized = key.lower()
        if normalized in _WINDOWS_VK_CODES:
            return _WINDOWS_VK_CODES[normalized]
        if len(key) == 1 and key.isascii() and key.isalnum():
            return ord(key.upper())
        return None

    def _scan_code(self, key: str) -> int | None:
        virtual_key = self._virtual_key(key)
        if virtual_key is None:
            return None
        scan_code = int(self._user32.MapVirtualKeyW(virtual_key, 0))
        return scan_code or None

    def supports(
        self,
        operation: str,
        *,
        keys: tuple[str, ...] = (),
        text: str | None = None,
    ) -> bool:
        del text
        if operation in {"key_press", "hotkey", "hold_key"}:
            return all(self._scan_code(key) is not None for key in keys)
        return operation in {
            "move",
            "scroll",
            "click",
            "mouse_down",
            "mouse_up",
            "drag",
            "type",
        }

    def pointer_position(self) -> tuple[int, int]:
        class Point(ctypes.Structure):
            _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

        point = Point()
        if not self._user32.GetCursorPos(ctypes.byref(point)):
            raise RuntimeError("Windows cursor position is unavailable")
        return int(point.x), int(point.y)

    def screen_size(self) -> tuple[int, int]:
        return (
            int(self._user32.GetSystemMetrics(_SM_CXVIRTUALSCREEN)),
            int(self._user32.GetSystemMetrics(_SM_CYVIRTUALSCREEN)),
        )

    def _submit(self, record: _Input) -> _SubmissionState:
        accepted = int(
            self._send_input(1, ctypes.byref(record), ctypes.sizeof(_Input))
        )
        if accepted == 1:
            return _SubmissionState.SUBMITTED
        if accepted == 0:
            return _SubmissionState.NOT_SUBMITTED
        return _SubmissionState.UNKNOWN

    def submit_batch(self, records: tuple[_Input, ...]) -> int:
        if not records:
            return 0
        record_array = (_Input * len(records))(*records)
        return int(
            self._send_input(
                len(records),
                record_array,
                ctypes.sizeof(_Input),
            )
        )

    @staticmethod
    def _absolute_coordinate(offset: int, extent: int) -> int:
        if extent <= 1:
            return 0
        span = extent - 1
        return (offset * 65_535 + span // 2) // span

    def move_record(self, x: int, y: int) -> _Input | None:
        left = int(self._user32.GetSystemMetrics(_SM_XVIRTUALSCREEN))
        top = int(self._user32.GetSystemMetrics(_SM_YVIRTUALSCREEN))
        width = int(self._user32.GetSystemMetrics(_SM_CXVIRTUALSCREEN))
        height = int(self._user32.GetSystemMetrics(_SM_CYVIRTUALSCREEN))
        if width <= 0 or height <= 0:
            return None
        if not (
            left <= x < left + width
            and top <= y < top + height
        ):
            return None
        absolute_x = self._absolute_coordinate(x - left, width)
        absolute_y = self._absolute_coordinate(y - top, height)
        return _Input(
            type=_INPUT_MOUSE,
            mi=_MouseInput(
                absolute_x,
                absolute_y,
                0,
                _MOUSEEVENTF_MOVE
                | _MOUSEEVENTF_VIRTUALDESK
                | _MOUSEEVENTF_ABSOLUTE,
                0,
                None,
            ),
        )

    def move(self, x: int, y: int) -> _SubmissionState:
        record = self.move_record(x, y)
        return (
            _SubmissionState.NOT_SUBMITTED
            if record is None
            else self._submit(record)
        )

    @staticmethod
    def _button_flag(button: MouseButton, *, up: bool) -> int:
        flags = {
            (MouseButton.LEFT, False): _MOUSEEVENTF_LEFTDOWN,
            (MouseButton.LEFT, True): _MOUSEEVENTF_LEFTUP,
            (MouseButton.RIGHT, False): _MOUSEEVENTF_RIGHTDOWN,
            (MouseButton.RIGHT, True): _MOUSEEVENTF_RIGHTUP,
            (MouseButton.MIDDLE, False): _MOUSEEVENTF_MIDDLEDOWN,
            (MouseButton.MIDDLE, True): _MOUSEEVENTF_MIDDLEUP,
        }
        return flags[(button, up)]

    def button_record(self, button: MouseButton, *, up: bool) -> _Input:
        return _Input(
            type=_INPUT_MOUSE,
            mi=_MouseInput(
                0,
                0,
                0,
                self._button_flag(button, up=up),
                0,
                None,
            ),
        )

    def _button(self, button: MouseButton, *, up: bool) -> _SubmissionState:
        return self._submit(self.button_record(button, up=up))

    def wheel_record(self, amount: int, *, horizontal: bool) -> _Input:
        delta = int(amount) * _WHEEL_DELTA
        return _Input(
            type=_INPUT_MOUSE,
            mi=_MouseInput(
                0,
                0,
                ctypes.c_uint32(delta).value,
                _MOUSEEVENTF_HWHEEL if horizontal else _MOUSEEVENTF_WHEEL,
                0,
                None,
            ),
        )

    def scroll(self, amount: int, *, horizontal: bool) -> _SubmissionState:
        if amount == 0:
            return _SubmissionState.NOT_SUBMITTED
        return self._submit(self.wheel_record(amount, horizontal=horizontal))

    def button_down(self, button: MouseButton) -> _SubmissionState:
        return self._button(button, up=False)

    def button_up(self, button: MouseButton) -> _SubmissionState:
        return self._button(button, up=True)

    def key_record(self, key: str, *, up: bool) -> _Input | None:
        scan_code = self._scan_code(key)
        if scan_code is None:
            return None
        flags = _KEYEVENTF_SCANCODE
        if key.lower() in _WINDOWS_EXTENDED_KEYS:
            flags |= _KEYEVENTF_EXTENDEDKEY
        if up:
            flags |= _KEYEVENTF_KEYUP
        return _Input(
            type=_INPUT_KEYBOARD,
            ki=_KeyBdInput(0, scan_code, flags, 0, None),
        )

    def _key(self, key: str, *, up: bool) -> _SubmissionState:
        record = self.key_record(key, up=up)
        return (
            _SubmissionState.NOT_SUBMITTED
            if record is None
            else self._submit(record)
        )

    def key_down(self, key: str) -> _SubmissionState:
        return self._key(key, up=False)

    def key_up(self, key: str) -> _SubmissionState:
        return self._key(key, up=True)

    def text_record(self, utf16_unit: int, *, up: bool) -> _Input:
        flags = _KEYEVENTF_UNICODE | (_KEYEVENTF_KEYUP if up else 0)
        return _Input(
            type=_INPUT_KEYBOARD,
            ki=_KeyBdInput(0, utf16_unit, flags, 0, None),
        )

    def _text(self, utf16_unit: int, *, up: bool) -> _SubmissionState:
        return self._submit(self.text_record(utf16_unit, up=up))

    def text_down(self, utf16_unit: int) -> _SubmissionState:
        return self._text(utf16_unit, up=False)

    def text_up(self, utf16_unit: int) -> _SubmissionState:
        return self._text(utf16_unit, up=True)


class _WindowsPlannedEvent(NamedTuple):
    kind: str
    record: _Input
    pointer_position: tuple[int, int] | None = None
    ledger_kind: str | None = None
    ledger_identity: object | None = None
    transition: str | None = None
    existing_hold: bool = False


class WindowsSendInputExecutor:
    """Translate complete P1-06 commands into bounded SendInput batches."""

    backend_name = "sendinput"
    text_ledger_key = "windows_text_batch"

    def __init__(self, *, backend: _WindowsSendInputBackend | None = None) -> None:
        self._backend = backend

    def _resolve_backend(self) -> _WindowsSendInputBackend:
        backend = self._backend or _load_backend(self.backend_name)
        if backend is None or not all(
            callable(getattr(backend, name, None))
            for name in (
                "submit_batch",
                "move_record",
                "button_record",
                "wheel_record",
                "key_record",
                "text_record",
                "pointer_position",
            )
        ):
            raise RuntimeError("the Windows SendInput backend is unavailable")
        self._backend = backend
        return backend

    def available(self) -> bool:
        try:
            backend = self._resolve_backend()
            return bool(
                backend.probe()
                and all(
                    backend.supports(operation, keys=keys, text=text)
                    for operation, keys, text in (
                        ("move", (), None),
                        ("scroll", (), None),
                        ("click", (), None),
                        ("mouse_down", (), None),
                        ("mouse_up", (), None),
                        ("drag", (), None),
                        ("key_press", ("a",), None),
                        ("hotkey", ("ctrl", "a"), None),
                        ("hold_key", ("shift",), None),
                        ("type", (), "a"),
                    )
                )
            )
        except Exception:
            return False

    def dispatch_pointer(
        self,
        session: PhysicalInputSession,
        request: AdapterPointerRequest,
        trace: InputExecutionTrace,
    ) -> None:
        backend = self._resolve_backend()
        operation = request.operation
        if operation == PointerOperation.MOVE:
            self._move(session, request, trace, backend)
        elif operation == PointerOperation.CLICK:
            self._click(session, request, trace, backend)
        elif operation == PointerOperation.MOUSE_DOWN:
            events = (
                self._move_event(
                    backend,
                    request.end_desktop_px.x,
                    request.end_desktop_px.y,
                ),
                self._button_event(backend, request.button, up=False),
            )
            self._require_total_capacity(len(events))
            self._submit_batch(session, trace, events, backend)
        elif operation == PointerOperation.MOUSE_UP:
            if session.held_button_backend(request.button) != self.backend_name:
                raise RuntimeError("held button belongs to another native backend")
            events = (
                self._button_event(
                    backend,
                    request.button,
                    up=True,
                    existing_hold=True,
                ),
            )
            self._require_total_capacity(1)
            self._submit_batch(session, trace, events, backend)
        elif operation == PointerOperation.DRAG:
            self._drag(session, request, trace, backend)
        elif operation == PointerOperation.SCROLL:
            events = [
                self._move_event(
                    backend,
                    request.end_desktop_px.x,
                    request.end_desktop_px.y,
                )
            ]
            if (
                not isinstance(request.scroll_delta_y, UnsetType)
                and request.scroll_delta_y
            ):
                events.append(
                    self._wheel_event(backend, request.scroll_delta_y, horizontal=False)
                )
            if (
                not isinstance(request.scroll_delta_x, UnsetType)
                and request.scroll_delta_x
            ):
                events.append(
                    self._wheel_event(backend, request.scroll_delta_x, horizontal=True)
                )
            self._require_total_capacity(len(events))
            self._submit_batch(session, trace, tuple(events), backend)
        else:  # pragma: no cover - closed contract guard
            raise RuntimeError(
                f"unsupported Windows pointer operation: {operation.value}"
            )

    def dispatch_keyboard(
        self,
        session: PhysicalInputSession,
        request: AdapterKeyboardRequest,
        trace: InputExecutionTrace,
    ) -> None:
        backend = self._resolve_backend()
        operation = request.operation
        if operation == KeyboardOperation.TYPE_TEXT:
            self._type_text(session, request, trace, backend)
        elif operation == KeyboardOperation.KEY_PRESS:
            self._key_press(session, request, trace, backend)
        elif operation == KeyboardOperation.HOTKEY:
            normalized = [_canonical_windows_key(key) for key in request.keys]
            if len(set(normalized)) != len(normalized):
                raise RuntimeError("duplicate simultaneous hotkey")
            events: list[_WindowsPlannedEvent] = []
            for key in normalized:
                events.append(self._key_event(backend, key, up=False))
            for key in reversed(normalized):
                events.append(self._key_event(backend, key, up=True))
            self._require_total_capacity(len(events))
            self._submit_batch(session, trace, tuple(events), backend)
        elif operation == KeyboardOperation.HOLD_KEY:
            self._require_total_capacity(2)
            self._submit_batch(
                session,
                trace,
                (self._key_event(backend, request.key, up=False),),
                backend,
            )
            _sleep_with_checkpoints(session, request.duration_ms / 1000)
            self._submit_batch(
                session,
                trace,
                (
                    self._key_event(
                        backend,
                        request.key,
                        up=True,
                        existing_hold=True,
                    ),
                ),
                backend,
            )
        elif operation == KeyboardOperation.PASTE:
            raise RuntimeError("clipboard paste requires a coordinator-owned plan")
        else:  # pragma: no cover - closed contract guard
            raise RuntimeError(
                f"unsupported Windows keyboard operation: {operation.value}"
            )

    @staticmethod
    def release(
        session: PhysicalInputSession,
        absolute_deadline_monotonic_ns: int,
    ) -> CleanupResult:
        return session.release(absolute_deadline_monotonic_ns)

    def _move(
        self,
        session: PhysicalInputSession,
        request: AdapterPointerRequest,
        trace: InputExecutionTrace,
        backend: _WindowsSendInputBackend,
    ) -> None:
        duration = request.duration_ms / 1000
        if duration <= 0:
            self._require_total_capacity(1)
            self._submit_batch(
                session,
                trace,
                (
                    self._move_event(
                        backend,
                        request.end_desktop_px.x,
                        request.end_desktop_px.y,
                    ),
                ),
                backend,
            )
            return
        try:
            start_x, start_y = backend.pointer_position()
        except Exception:
            self._require_total_capacity(1)
            _sleep_with_checkpoints(session, duration)
            self._submit_batch(
                session,
                trace,
                (
                    self._move_event(
                        backend,
                        request.end_desktop_px.x,
                        request.end_desktop_px.y,
                    ),
                ),
                backend,
            )
            return
        steps = max(1, math.ceil(duration * 60))
        self._require_total_capacity(steps)
        started = time.monotonic()
        for index in range(1, steps + 1):
            _sleep_until_with_checkpoints(
                session,
                started + duration * index / steps,
            )
            x = round(start_x + (request.end_desktop_px.x - start_x) * index / steps)
            y = round(start_y + (request.end_desktop_px.y - start_y) * index / steps)
            self._submit_batch(
                session,
                trace,
                (self._move_event(backend, x, y),),
                backend,
            )

    def _click(
        self,
        session: PhysicalInputSession,
        request: AdapterPointerRequest,
        trace: InputExecutionTrace,
        backend: _WindowsSendInputBackend,
    ) -> None:
        total = 1 + 2 * request.click_count
        self._require_total_capacity(total)
        interval = (
            0.0
            if isinstance(request.interval_ms, UnsetType)
            else request.interval_ms / 1000
        )
        move = self._move_event(
            backend,
            request.end_desktop_px.x,
            request.end_desktop_px.y,
        )
        pairs = tuple(
            (
                self._button_event(backend, request.button, up=False),
                self._button_event(backend, request.button, up=True),
            )
            for _ in range(request.click_count)
        )
        if interval <= 0:
            self._submit_batch(
                session,
                trace,
                (move,) + tuple(event for pair in pairs for event in pair),
                backend,
            )
            return
        self._submit_batch(session, trace, (move,) + pairs[0], backend)
        for pair in pairs[1:]:
            _sleep_with_checkpoints(session, interval)
            self._submit_batch(session, trace, pair, backend)

    def _drag(
        self,
        session: PhysicalInputSession,
        request: AdapterPointerRequest,
        trace: InputExecutionTrace,
        backend: _WindowsSendInputBackend,
    ) -> None:
        steps = max(1, request.steps)
        total = steps + 3
        self._require_total_capacity(total)
        motions = tuple(
            self._move_event(
                backend,
                round(
                    request.start_desktop_px.x
                    + (request.end_desktop_px.x - request.start_desktop_px.x)
                    * index
                    / steps
                ),
                round(
                    request.start_desktop_px.y
                    + (request.end_desktop_px.y - request.start_desktop_px.y)
                    * index
                    / steps
                ),
            )
            for index in range(1, steps + 1)
        )
        start = self._move_event(
            backend,
            request.start_desktop_px.x,
            request.start_desktop_px.y,
        )
        down = self._button_event(backend, request.button, up=False)
        if request.duration_ms <= 0:
            up = self._button_event(backend, request.button, up=True)
            self._submit_batch(session, trace, (start, down) + motions + (up,), backend)
            return
        self._submit_batch(session, trace, (start, down), backend)
        started = time.monotonic()
        duration = request.duration_ms / 1000
        for index, motion in enumerate(motions, start=1):
            _sleep_until_with_checkpoints(
                session,
                started + duration * index / steps,
            )
            if index == steps:
                self._submit_batch(
                    session,
                    trace,
                    (
                        motion,
                        self._button_event(
                            backend,
                            request.button,
                            up=True,
                            existing_hold=True,
                        ),
                    ),
                    backend,
                )
            else:
                self._submit_batch(session, trace, (motion,), backend)

    def _key_press(
        self,
        session: PhysicalInputSession,
        request: AdapterKeyboardRequest,
        trace: InputExecutionTrace,
        backend: _WindowsSendInputBackend,
    ) -> None:
        total = 2 * request.presses
        self._require_total_capacity(total)
        pairs = tuple(
            (
                self._key_event(backend, request.key, up=False),
                self._key_event(backend, request.key, up=True),
            )
            for _ in range(request.presses)
        )
        interval = request.interval_ms / 1000
        if interval <= 0:
            self._submit_batch(
                session,
                trace,
                tuple(event for pair in pairs for event in pair),
                backend,
            )
            return
        for index, pair in enumerate(pairs):
            if index:
                _sleep_with_checkpoints(session, interval)
            self._submit_batch(session, trace, pair, backend)

    def _type_text(
        self,
        session: PhysicalInputSession,
        request: AdapterKeyboardRequest,
        trace: InputExecutionTrace,
        backend: _WindowsSendInputBackend,
    ) -> None:
        control_keys = {
            "\b": "backspace",
            "\t": "tab",
            "\n": "enter",
            "\r": "enter",
            "\x1b": "esc",
        }
        planned_characters: list[
            tuple[tuple[_WindowsPlannedEvent, ...], tuple[int, ...]]
        ] = []
        for character in request.text:
            control_key = control_keys.get(character)
            if control_key is not None:
                events = (
                    self._key_event(backend, control_key, up=False),
                    self._key_event(backend, control_key, up=True),
                )
                planned_characters.append((events, ()))
                continue
            units = tuple(_utf16_units(character))
            planned_characters.append((self._text_events(backend, units), units))
        total = sum(len(events) for events, _units in planned_characters)
        self._require_total_capacity(total)
        if total == 0:
            return
        interval = request.interval_ms / 1000
        if interval <= 0:
            units = tuple(
                unit
                for _events, character_units in planned_characters
                for unit in character_units
            )
            self._submit_batch(
                session,
                trace,
                tuple(
                    event
                    for events, _units in planned_characters
                    for event in events
                ),
                backend,
                text_units=units,
            )
            return
        for index, (events, units) in enumerate(planned_characters):
            if index:
                _sleep_with_checkpoints(session, interval)
            self._submit_batch(
                session,
                trace,
                events,
                backend,
                text_units=units,
            )

    @staticmethod
    def _require_total_capacity(total: int) -> None:
        if total < 0:
            raise ValueError("native input event count cannot be negative")

    @staticmethod
    def _move_event(
        backend: _WindowsSendInputBackend,
        x: int,
        y: int,
    ) -> _WindowsPlannedEvent:
        record = backend.move_record(x, y)
        if record is None:
            raise RuntimeError("desktop point is outside the virtual screen")
        return _WindowsPlannedEvent(
            kind="pointer_move",
            record=record,
            pointer_position=(x, y),
        )

    @staticmethod
    def _button_event(
        backend: _WindowsSendInputBackend,
        button: MouseButton,
        *,
        up: bool,
        existing_hold: bool = False,
    ) -> _WindowsPlannedEvent:
        return _WindowsPlannedEvent(
            kind="button_up" if up else "button_down",
            record=backend.button_record(button, up=up),
            ledger_kind="button",
            ledger_identity=button,
            transition="up" if up else "down",
            existing_hold=existing_hold,
        )

    @staticmethod
    def _wheel_event(
        backend: _WindowsSendInputBackend,
        amount: int,
        *,
        horizontal: bool,
    ) -> _WindowsPlannedEvent:
        return _WindowsPlannedEvent(
            kind="horizontal_scroll" if horizontal else "vertical_scroll",
            record=backend.wheel_record(amount, horizontal=horizontal),
        )

    @staticmethod
    def _key_event(
        backend: _WindowsSendInputBackend,
        key: str,
        *,
        up: bool,
        existing_hold: bool = False,
    ) -> _WindowsPlannedEvent:
        normalized = _canonical_windows_key(key)
        record = backend.key_record(normalized, up=up)
        if record is None:
            raise RuntimeError("named key is unsupported by SendInput")
        return _WindowsPlannedEvent(
            kind="key_up" if up else "key_down",
            record=record,
            ledger_kind="key",
            ledger_identity=normalized,
            transition="up" if up else "down",
            existing_hold=existing_hold,
        )

    def _text_events(
        self,
        backend: _WindowsSendInputBackend,
        units: tuple[int, ...],
    ) -> tuple[_WindowsPlannedEvent, ...]:
        events: list[_WindowsPlannedEvent] = []
        for unit in units:
            events.extend(
                (
                    _WindowsPlannedEvent(
                        kind="text_key_down",
                        record=backend.text_record(unit, up=False),
                        ledger_kind="key",
                        ledger_identity=self.text_ledger_key,
                        transition="down",
                    ),
                    _WindowsPlannedEvent(
                        kind="text_key_up",
                        record=backend.text_record(unit, up=True),
                        ledger_kind="key",
                        ledger_identity=self.text_ledger_key,
                        transition="up",
                    ),
                )
            )
        return tuple(events)

    def _submit_batch(
        self,
        session: PhysicalInputSession,
        trace: InputExecutionTrace,
        events: tuple[_WindowsPlannedEvent, ...],
        backend: _WindowsSendInputBackend,
        *,
        text_units: tuple[int, ...] = (),
    ) -> None:
        if not events:
            return
        session.checkpoint()
        pointer_events = [
            event for event in events if event.pointer_position is not None
        ]
        try:
            pointer_before = backend.pointer_position() if pointer_events else None
        except Exception:
            pointer_before = None
        reservations = self._new_reservations(events)
        accepted: int | None = None
        with session.native_dispatch():
            self._reserve(
                session,
                reservations,
                backend,
                text_units=text_units,
            )
            trace.backend_name = backend.name
            trace.call_started = True
            try:
                accepted = backend.submit_batch(tuple(event.record for event in events))
            except Exception:
                self._mark_uncertain(session, reservations)
                trace.call_returned = False
                trace.provider_accepted = None
                trace.native_error_category = "native_submission_unknown"
                for event in events:
                    trace.record_attempt(event.kind, None)
                raise
            if not isinstance(accepted, int) or accepted < 0 or accepted > len(events):
                self._mark_uncertain(session, reservations)
                trace.call_returned = True
                trace.provider_accepted = None
                trace.native_error_category = "native_submission_invalid_count"
                for event in events:
                    trace.record_attempt(event.kind, None)
                raise _InputSubmissionError(_SubmissionState.UNKNOWN)
            self._settle_reservations(session, reservations, events, accepted)
            self._settle_existing_holds(session, events, accepted)
        trace.call_returned = True
        trace.provider_accepted = accepted == len(events)
        for index, event in enumerate(events):
            trace.record_attempt(event.kind, index < accepted)
        if any(
            index < accepted and event.pointer_position is not None
            for index, event in enumerate(events)
        ):
            try:
                pointer_after = backend.pointer_position()
            except Exception:
                pointer_after = None
            if pointer_after is not None:
                final_expected = next(
                    event.pointer_position
                    for index, event in reversed(tuple(enumerate(events)))
                    if index < accepted and event.pointer_position is not None
                )
                moved = (
                    None
                    if pointer_before is None
                    else pointer_after != pointer_before
                )
                if moved is not None:
                    trace.system_pointer_moved = (
                        trace.system_pointer_moved is True or moved
                    )
                if trace.system_pointer_moved is True:
                    trace.final_cursor_position = pointer_after
                if pointer_after != final_expected:
                    trace.native_error_category = "cursor_readback_mismatch"
            else:
                trace.native_error_category = "cursor_readback_unavailable"
        session.checkpoint()
        if accepted != len(events):
            trace.native_error_category = (
                "native_submission_rejected"
                if accepted == 0
                else "native_submission_partial"
            )
            raise _InputSubmissionError(_SubmissionState.NOT_SUBMITTED)

    @staticmethod
    def _new_reservations(
        events: tuple[_WindowsPlannedEvent, ...],
    ) -> tuple[tuple[str, object], ...]:
        reservations: list[tuple[str, object]] = []
        for event in events:
            key = (event.ledger_kind, event.ledger_identity)
            if (
                event.transition == "down"
                and not event.existing_hold
                and event.ledger_kind is not None
                and key not in reservations
            ):
                reservations.append(key)
        return tuple(reservations)

    def _reserve(
        self,
        session: PhysicalInputSession,
        reservations: tuple[tuple[str, object], ...],
        backend: _WindowsSendInputBackend,
        *,
        text_units: tuple[int, ...],
    ) -> None:
        for kind, identity in reservations:
            if kind == "button":
                session.reserve_button_down(
                    identity,
                    backend=backend.name,
                    release=_release_button_callback(backend, identity),
                )
            elif identity == self.text_ledger_key:
                session.reserve_key_down(
                    self.text_ledger_key,
                    backend=backend.name,
                    release=_release_text_units_callback(backend, text_units),
                    modifier=False,
                    diagnostic_key="text_key",
                )
            else:
                session.reserve_key_down(
                    str(identity),
                    backend=backend.name,
                    release=_release_key_callback(backend, str(identity)),
                )

    @staticmethod
    def _mark_uncertain(
        session: PhysicalInputSession,
        reservations: tuple[tuple[str, object], ...],
    ) -> None:
        for kind, identity in reservations:
            if kind == "button":
                session.mark_button_down_uncertain(identity)
            else:
                session.mark_key_down_uncertain(str(identity))

    @staticmethod
    def _settle_reservations(
        session: PhysicalInputSession,
        reservations: tuple[tuple[str, object], ...],
        events: tuple[_WindowsPlannedEvent, ...],
        accepted: int,
    ) -> None:
        for kind, identity in reservations:
            held = False
            for event in events[:accepted]:
                if event.ledger_kind == kind and event.ledger_identity == identity:
                    held = event.transition == "down"
            if kind == "button":
                if held:
                    session.confirm_button_down(identity)
                else:
                    session.discard_button_down(identity)
            elif held:
                session.confirm_key_down(str(identity))
            else:
                session.discard_key_down(str(identity))

    @staticmethod
    def _settle_existing_holds(
        session: PhysicalInputSession,
        events: tuple[_WindowsPlannedEvent, ...],
        accepted: int,
    ) -> None:
        for event in events[:accepted]:
            if not event.existing_hold or event.transition != "up":
                continue
            if event.ledger_kind == "button":
                session.record_button_up(event.ledger_identity)
            elif event.ledger_kind == "key":
                session.record_key_up(str(event.ledger_identity))




class _LinuxYdotoolWtypeBackend(_BaseBackend):
    name = "ydotool_wtype"
    supports_unicode_text = True

    # evdev KEY_* codes (linux/input-event-codes.h). ydotool key takes
    # KEYCODE:PRESSED pairs, so :1 holds a key down and :0 releases it —
    # the only hold-capable path on Wayland (wtype exits per call and
    # auto-releases modifiers, so it cannot hold arbitrary keys).
    _YDOTOOL_KEYCODES = {
        "esc": 1, "escape": 1,
        "1": 2, "2": 3, "3": 4, "4": 5, "5": 6,
        "6": 7, "7": 8, "8": 9, "9": 10, "0": 11,
        "minus": 12, "-": 12, "equal": 13, "=": 13,
        "backspace": 14, "tab": 15,
        "q": 16, "w": 17, "e": 18, "r": 19, "t": 20,
        "y": 21, "u": 22, "i": 23, "o": 24, "p": 25,
        "leftbrace": 26, "[": 26, "rightbrace": 27, "]": 27,
        "enter": 28, "return": 28,
        "leftctrl": 29, "lctrl": 29, "ctrl": 29, "control": 29,
        "a": 30, "s": 31, "d": 32, "f": 33, "g": 34,
        "h": 35, "j": 36, "k": 37, "l": 38,
        "semicolon": 39, ";": 39, "apostrophe": 40, "'": 40,
        "grave": 41, "`": 41,
        "leftshift": 42, "lshift": 42, "shift": 42,
        "backslash": 43, "\\": 43,
        "z": 44, "x": 45, "c": 46, "v": 47, "b": 48,
        "n": 49, "m": 50,
        "comma": 51, ",": 51, "dot": 52, ".": 52, "slash": 53, "/": 53,
        "rightshift": 54, "rshift": 54,
        "leftalt": 56, "lalt": 56, "alt": 56,
        "space": 57, "spacebar": 57,
        "capslock": 58,
        "f1": 59, "f2": 60, "f3": 61, "f4": 62, "f5": 63,
        "f6": 64, "f7": 65, "f8": 66, "f9": 67, "f10": 68,
        "numlock": 69, "scrolllock": 70,
        "kpenter": 96,
        "rightctrl": 97, "rctrl": 97,
        "rightalt": 100, "ralt": 100,
        "home": 102, "up": 103, "pageup": 104, "pgup": 104,
        "left": 105, "right": 106, "end": 107, "down": 108,
        "pagedown": 109, "pgdn": 109,
        "insert": 110, "ins": 110, "delete": 111, "del": 111,
        "f11": 87, "f12": 88,
        "leftmeta": 125, "lmeta": 125, "meta": 125, "super": 125,
        "cmd": 125, "command": 125, "win": 125, "logo": 125,
        "rightmeta": 126, "rmeta": 126, "rightsuper": 126,
        "f13": 183, "f14": 184, "f15": 185, "f16": 186, "f17": 187,
        "f18": 188, "f19": 189, "f20": 190, "f21": 191, "f22": 192,
        "f23": 193, "f24": 194,
    }
    _BUTTON_DOWN = {
        MouseButton.LEFT: "0x40",
        MouseButton.RIGHT: "0x41",
        MouseButton.MIDDLE: "0x42",
    }
    _BUTTON_UP = {
        MouseButton.LEFT: "0x80",
        MouseButton.RIGHT: "0x81",
        MouseButton.MIDDLE: "0x82",
    }

    def probe(self) -> bool:
        if os.environ.get("XDG_SESSION_TYPE", "").strip().lower() != "wayland" and not os.environ.get("WAYLAND_DISPLAY", "").strip():
            return False
        if shutil.which("ydotool") is None or shutil.which("wtype") is None:
            return False
        explicit = os.environ.get("YDOTOOL_SOCKET", "").strip()
        if explicit:
            return os.path.exists(explicit)
        runtime_dir = os.environ.get("XDG_RUNTIME_DIR", "").strip()
        candidates = [os.path.join(runtime_dir, ".ydotool_socket")] if runtime_dir else []
        candidates.append("/tmp/.ydotool_socket")
        return any(os.path.exists(path) for path in candidates)

    def _ydotool_keycode(self, key: str) -> int | None:
        return self._YDOTOOL_KEYCODES.get(key.lower())

    def supports(
        self,
        operation: str,
        *,
        keys: tuple[str, ...] = (),
        text: str | None = None,
    ) -> bool:
        if operation in {"key_press", "hotkey", "hold_key"}:
            return all(self._ydotool_keycode(key) is not None for key in keys)
        if operation == "type":
            return text is not None
        del keys, text
        return operation in {
            "move",
            "click",
            "mouse_down",
            "mouse_up",
            "drag",
        }

    def _ydotool(self, *args: str) -> _SubmissionState:
        subprocess.run(["ydotool", *args], check=True, timeout=5.0)
        return _SubmissionState.SUBMITTED

    def _wtype(self, *args: str) -> _SubmissionState:
        subprocess.run(["wtype", *args], check=True, timeout=5.0)
        return _SubmissionState.SUBMITTED

    def move(self, x: int, y: int) -> _SubmissionState:
        return self._ydotool("mousemove", "--absolute", str(x), str(y))

    def button_down(self, button: MouseButton) -> _SubmissionState:
        code = self._BUTTON_DOWN.get(button)
        if code is None:
            return _SubmissionState.NOT_SUBMITTED
        return self._ydotool("click", code)

    def button_up(self, button: MouseButton) -> _SubmissionState:
        code = self._BUTTON_UP.get(button)
        if code is None:
            return _SubmissionState.NOT_SUBMITTED
        return self._ydotool("click", code)

    def key_down(self, key: str) -> _SubmissionState:
        code = self._ydotool_keycode(key)
        if code is None:
            return _SubmissionState.NOT_SUBMITTED
        return self._ydotool("key", f"{code}:1")

    def key_up(self, key: str) -> _SubmissionState:
        code = self._ydotool_keycode(key)
        if code is None:
            return _SubmissionState.NOT_SUBMITTED
        return self._ydotool("key", f"{code}:0")

    def text_down(self, utf16_unit: int) -> _SubmissionState:
        character = chr(utf16_unit)
        return self._wtype("--", character)

    def text_up(self, utf16_unit: int) -> _SubmissionState:
        del utf16_unit
        return _SubmissionState.SUBMITTED


class _LinuxXTestBackend(_BaseBackend):
    name = "xlib_xtest"
    scroll_button_pairs = True

    _KEY_ALIASES = {
        "alt": "Alt_L",
        "backspace": "BackSpace",
        "capslock": "Caps_Lock",
        "command": "Super_L",
        "control": "Control_L",
        "ctrl": "Control_L",
        "delete": "Delete",
        "down": "Down",
        "end": "End",
        "enter": "Return",
        "esc": "Escape",
        "escape": "Escape",
        "home": "Home",
        "insert": "Insert",
        "left": "Left",
        "meta": "Super_L",
        "numlock": "Num_Lock",
        "pagedown": "Next",
        "pageup": "Prior",
        "return": "Return",
        "right": "Right",
        "shift": "Shift_L",
        "space": "space",
        "super": "Super_L",
        "tab": "Tab",
        "up": "Up",
        "win": "Super_L",
    }
    _SHIFTED_TEXT_KEYS = {
        "~": "`",
        "!": "1",
        "@": "2",
        "#": "3",
        "$": "4",
        "%": "5",
        "^": "6",
        "&": "7",
        "*": "8",
        "(": "9",
        ")": "0",
        "_": "-",
        "+": "=",
        "{": "[",
        "}": "]",
        "|": "\\",
        ":": ";",
        '"': "'",
        "<": ",",
        ">": ".",
        "?": "/",
    }
    _CONTROL_TEXT_KEYS = {
        "\b": "backspace",
        "\t": "tab",
        "\n": "enter",
        "\r": "enter",
        "\x1b": "esc",
    }
    # Text characters the keymap lacks (accents, CJK, emoji) are typed by
    # binding their keysym to a spare keycode first, as xdotool does. Clients
    # translate a key with the keymap current when they process it, so a
    # keycode is only rebound once it has been idle this long.
    _SCRATCH_REUSE_SECONDS = 0.25

    def __init__(
        self,
        *,
        display=None,
        x_module=None,
        xtest_module=None,
        xk_module=None,
    ) -> None:
        if display is None:
            if (
                platform.system() != "Linux"
                or not os.environ.get("DISPLAY", "").strip()
            ):
                raise RuntimeError("XTest requires the current DISPLAY")
            display_module = importlib.import_module("Xlib.display")
            display = display_module.Display()
        self._display = display
        self._x = x_module or importlib.import_module("Xlib.X")
        self._xtest = xtest_module or importlib.import_module("Xlib.ext.xtest")
        self._xk = xk_module
        self._scratch_keycodes: list[int] | None = None
        self._scratch_bound: dict[int, int] = {}
        self._scratch_used_at: dict[int, float] = {}

    def probe(self) -> bool:
        try:
            has_extension = getattr(self._display, "has_extension", None)
            if has_extension is not None and not bool(has_extension("XTEST")):
                return False
            sync = getattr(self._display, "sync", None)
            if callable(sync):
                sync()
            return True
        except Exception:
            return False

    def close(self) -> None:
        if self._scratch_bound:
            try:
                for keycode in set(self._scratch_bound.values()):
                    self._display.change_keyboard_mapping(keycode, [(0, 0)])
                self._display.sync()
            except Exception:
                pass
            self._scratch_bound.clear()
        close = getattr(self._display, "close", None)
        if callable(close):
            close()

    @classmethod
    def _text_key(cls, character: str) -> str | None:
        if character in cls._CONTROL_TEXT_KEYS:
            return cls._CONTROL_TEXT_KEYS[character]
        if character in cls._SHIFTED_TEXT_KEYS:
            return cls._SHIFTED_TEXT_KEYS[character]
        if character.isascii() and (character.isalnum() or character == " "):
            return character.lower() if character.isalpha() else character
        if character.isprintable() and len(character) == 1:
            return character
        return None

    @staticmethod
    def _character_keysym(character: str) -> int:
        """X11 keysym for one character: Latin-1 directly, else the Unicode keysym range."""
        codepoint = ord(character)
        if 0x20 <= codepoint <= 0x7E or 0xA0 <= codepoint <= 0xFF:
            return codepoint
        return 0x01000000 | codepoint

    def _keysym(self, key: str) -> int:
        if self._xk is None:
            self._xk = importlib.import_module("Xlib.XK")
        normalized = "space" if key == " " else key.strip()
        if not normalized:
            return 0
        if len(normalized) == 1 and not normalized.isascii():
            return self._character_keysym(normalized)
        keysym_name = self._KEY_ALIASES.get(normalized.lower(), normalized)
        if normalized.lower().startswith("f") and normalized[1:].isdigit():
            keysym_name = normalized.upper()
        keysym = int(self._xk.string_to_keysym(keysym_name))
        if keysym == 0 and len(keysym_name) == 1:
            keysym = ord(keysym_name)
        return keysym

    def _keycode(self, key: str, *, bind: bool = False) -> int:
        """Keycode for ``key``; with ``bind``, borrow a spare keycode for a text character."""
        keysym = self._keysym(key)
        if keysym == 0:
            return 0
        keycode = int(self._display.keysym_to_keycode(keysym))
        if keycode > 0 and len(key) == 1 and not key.isascii():
            # Typing sends no Shift or AltGr for these, so the key must
            # produce the character on its own; otherwise use a spare keycode.
            if int(self._display.keycode_to_keysym(keycode, 0)) != keysym:
                keycode = 0
        if keycode > 0 or len(key) != 1:
            return keycode
        if keysym in self._scratch_bound:
            return self._scratch_bound[keysym]
        if not bind:
            return -1 if self._spare_keycodes() else 0
        return self._bind_scratch(keysym)

    def _spare_keycodes(self) -> list[int]:
        """Keycodes with no keysyms in the current keymap (no physical key produces them)."""
        if self._scratch_keycodes is None:
            self._scratch_keycodes = []
            try:
                info = self._display.display.info
                first, last = int(info.min_keycode), int(info.max_keycode)
                mapping = self._display.get_keyboard_mapping(first, last - first + 1)
            except Exception:
                return self._scratch_keycodes
            self._scratch_keycodes = [
                first + index for index, row in enumerate(mapping) if not any(row)
            ]
        return self._scratch_keycodes

    def _bind_scratch(self, keysym: int) -> int:
        spare = self._spare_keycodes()
        if not spare:
            return 0
        keycode = min(spare, key=lambda code: self._scratch_used_at.get(code, 0.0))
        idle = time.monotonic() - self._scratch_used_at.get(keycode, 0.0)
        if idle < self._SCRATCH_REUSE_SECONDS:
            time.sleep(self._SCRATCH_REUSE_SECONDS - idle)
        for bound_keysym, bound_keycode in list(self._scratch_bound.items()):
            if bound_keycode == keycode:
                del self._scratch_bound[bound_keysym]
        # Same keysym in the shifted column, so a held Shift cannot change it.
        self._display.change_keyboard_mapping(keycode, [(keysym, keysym)])
        self._display.sync()
        self._scratch_bound[keysym] = keycode
        self._scratch_used_at[keycode] = time.monotonic()
        return keycode

    def supports(
        self,
        operation: str,
        *,
        keys: tuple[str, ...] = (),
        text: str | None = None,
    ) -> bool:
        if operation in {"key_press", "hotkey", "hold_key"}:
            return all(self._keycode(key) > 0 for key in keys)
        if operation == "type":
            # -1 means typeable through a spare keycode once the key goes down.
            return text is not None and all(
                (key := self._text_key(character)) is not None
                and self._keycode(key) != 0
                for character in text
            )
        del keys, text
        return operation in {
            "move",
            "scroll",
            "click",
            "mouse_down",
            "mouse_up",
            "drag",
        }

    def screen_size(self) -> tuple[int, int]:
        geometry = self._display.screen().root.get_geometry()
        return int(geometry.width), int(geometry.height)

    def pointer_position(self) -> tuple[int, int]:
        pointer = self._display.screen().root.query_pointer()
        return int(pointer.root_x), int(pointer.root_y)

    def _emit(self, event_type, *args, **kwargs) -> _SubmissionState:
        self._xtest.fake_input(self._display, event_type, *args, **kwargs)
        self._display.sync()
        return _SubmissionState.SUBMITTED

    def move(self, x: int, y: int) -> _SubmissionState:
        return self._emit(self._x.MotionNotify, x=x, y=y)

    @staticmethod
    def _button_number(button: MouseButton) -> int:
        return {
            MouseButton.LEFT: 1,
            MouseButton.MIDDLE: 2,
            MouseButton.RIGHT: 3,
        }[button]

    def button_down(self, button: MouseButton) -> _SubmissionState:
        return self._emit(self._x.ButtonPress, self._button_number(button))

    def button_up(self, button: MouseButton) -> _SubmissionState:
        return self._emit(self._x.ButtonRelease, self._button_number(button))

    @staticmethod
    def _scroll_button_number(direction: int, *, horizontal: bool) -> int:
        if horizontal:
            return 7 if direction > 0 else 6
        return 4 if direction > 0 else 5

    def scroll_button(
        self,
        direction: int,
        *,
        horizontal: bool,
        pressed: bool,
    ) -> _SubmissionState:
        if direction == 0:
            return _SubmissionState.NOT_SUBMITTED
        event_type = self._x.ButtonPress if pressed else self._x.ButtonRelease
        return self._emit(
            event_type,
            self._scroll_button_number(direction, horizontal=horizontal),
        )

    def scroll(self, amount: int, *, horizontal: bool) -> _SubmissionState:
        if abs(amount) != 1:
            return _SubmissionState.NOT_SUBMITTED
        result = self.scroll_button(
            amount,
            horizontal=horizontal,
            pressed=True,
        )
        if result != _SubmissionState.SUBMITTED:
            return result
        return self.scroll_button(
            amount,
            horizontal=horizontal,
            pressed=False,
        )

    def key_down(self, key: str) -> _SubmissionState:
        keycode = self._keycode(key, bind=True)
        if keycode <= 0:
            return _SubmissionState.NOT_SUBMITTED
        return self._emit(self._x.KeyPress, keycode)

    def key_up(self, key: str) -> _SubmissionState:
        keycode = self._keycode(key)
        if keycode <= 0:
            return _SubmissionState.NOT_SUBMITTED
        if keycode in self._scratch_used_at:
            self._scratch_used_at[keycode] = time.monotonic()
        return self._emit(self._x.KeyRelease, keycode)


class _MacQuartzBackend(_BaseBackend):
    name = "quartz"

    _KEY_CODES = {
        "a": 0,
        "s": 1,
        "d": 2,
        "f": 3,
        "h": 4,
        "g": 5,
        "z": 6,
        "x": 7,
        "c": 8,
        "v": 9,
        "b": 11,
        "q": 12,
        "w": 13,
        "e": 14,
        "r": 15,
        "y": 16,
        "t": 17,
        "1": 18,
        "2": 19,
        "3": 20,
        "4": 21,
        "6": 22,
        "5": 23,
        "=": 24,
        "9": 25,
        "7": 26,
        "-": 27,
        "8": 28,
        "0": 29,
        "]": 30,
        "o": 31,
        "u": 32,
        "[": 33,
        "i": 34,
        "p": 35,
        "enter": 36,
        "l": 37,
        "j": 38,
        "'": 39,
        "k": 40,
        ";": 41,
        "\\": 42,
        ",": 43,
        "/": 44,
        "n": 45,
        "m": 46,
        ".": 47,
        "tab": 48,
        "space": 49,
        "`": 50,
        "backspace": 51,
        "escape": 53,
        "command": 55,
        "shift": 56,
        "capslock": 57,
        "option": 58,
        "control": 59,
        "rightshift": 60,
        "rightoption": 61,
        "rightcontrol": 62,
        "function": 63,
        "f17": 64,
        "keypad_decimal": 65,
        "keypad_multiply": 67,
        "keypad_plus": 69,
        "keypad_clear": 71,
        "volumeup": 72,
        "volumedown": 73,
        "mute": 74,
        "keypad_divide": 75,
        "keypad_enter": 76,
        "keypad_minus": 78,
        "f18": 79,
        "f19": 80,
        "keypad_equal": 81,
        "keypad_0": 82,
        "keypad_1": 83,
        "keypad_2": 84,
        "keypad_3": 85,
        "keypad_4": 86,
        "keypad_5": 87,
        "keypad_6": 88,
        "keypad_7": 89,
        "f20": 90,
        "keypad_8": 91,
        "keypad_9": 92,
        "f5": 96,
        "f6": 97,
        "f7": 98,
        "f3": 99,
        "f8": 100,
        "f9": 101,
        "f11": 103,
        "f13": 105,
        "f16": 106,
        "f14": 107,
        "f10": 109,
        "f12": 111,
        "f15": 113,
        "help": 114,
        "home": 115,
        "pageup": 116,
        "delete": 117,
        "f4": 118,
        "end": 119,
        "f2": 120,
        "pagedown": 121,
        "f1": 122,
        "left": 123,
        "right": 124,
        "down": 125,
        "up": 126,
    }
    _ALIASES = {
        "alt": "option",
        "cmd": "command",
        "ctrl": "control",
        "del": "delete",
        "esc": "escape",
        "fn": "function",
        "meta": "command",
        "return": "enter",
        "super": "command",
    }

    def __init__(self, *, quartz=None) -> None:
        if quartz is None:
            if platform.system() != "Darwin":
                raise RuntimeError("Quartz input is available only on macOS")
            quartz = importlib.import_module("Quartz")
        self._quartz = quartz
        source_create = getattr(quartz, "CGEventSourceCreate", None)
        source_state = getattr(quartz, "kCGEventSourceStateHIDSystemState", None)
        self._source = (
            source_create(source_state)
            if callable(source_create) and source_state is not None
            else None
        )
        self._point = (0, 0)
        self._held_buttons: set[MouseButton] = set()

    def probe(self) -> bool:
        required = (
            "CGEventCreateMouseEvent",
            "CGEventCreateKeyboardEvent",
            "CGEventCreateScrollWheelEvent",
            "CGEventPost",
            "kCGHIDEventTap",
        )
        if not all(hasattr(self._quartz, name) for name in required):
            return False
        preflight = getattr(self._quartz, "CGPreflightPostEventAccess", None)
        return not callable(preflight) or bool(preflight())

    def supports(
        self,
        operation: str,
        *,
        keys: tuple[str, ...] = (),
        text: str | None = None,
    ) -> bool:
        if operation in {"key_press", "hotkey", "hold_key"}:
            return all(self.key_code(key) is not None for key in keys)
        if operation == "type":
            if text is None:
                return False
            try:
                text.encode("utf-16-le", "strict")
            except UnicodeEncodeError:
                return False
            return True
        return operation in {
            "move",
            "scroll",
            "click",
            "mouse_down",
            "mouse_up",
            "drag",
        }

    @classmethod
    def normalize_key(cls, key: str) -> str:
        normalized = key.strip().lower()
        return cls._ALIASES.get(normalized, normalized)

    @classmethod
    def key_code(cls, key: str) -> int | None:
        return cls._KEY_CODES.get(cls.normalize_key(key))

    @classmethod
    def is_modifier(cls, key: str) -> bool:
        return cls.normalize_key(key) in {
            "command",
            "shift",
            "capslock",
            "option",
            "control",
            "rightshift",
            "rightoption",
            "rightcontrol",
            "function",
        }

    def pointer_position(self) -> tuple[int, int]:
        event = self._quartz.CGEventCreate(None)
        if event is None:
            raise RuntimeError("Quartz cursor readback is unavailable")
        point = self._quartz.CGEventGetLocation(event)
        return (
            _round_macos_coordinate(float(point.x)),
            _round_macos_coordinate(float(point.y)),
        )

    def mouse_event(
        self,
        event_type: int,
        point: tuple[int, int],
        button: MouseButton,
        *,
        click_state: int = 1,
    ):
        quartz_button = {
            MouseButton.LEFT: self._quartz.kCGMouseButtonLeft,
            MouseButton.RIGHT: self._quartz.kCGMouseButtonRight,
            MouseButton.MIDDLE: self._quartz.kCGMouseButtonCenter,
        }[button]
        event = self._quartz.CGEventCreateMouseEvent(
            self._source,
            event_type,
            point,
            quartz_button,
        )
        if event is None:
            raise RuntimeError("Quartz mouse event creation failed")
        field = getattr(self._quartz, "kCGMouseEventClickState", None)
        if field is not None:
            self._quartz.CGEventSetIntegerValueField(
                event,
                field,
                click_state,
            )
        return event

    def scroll_event(
        self,
        delta_x: int,
        delta_y: int,
        *,
        point: tuple[int, int] | None = None,
    ):
        event = self._quartz.CGEventCreateScrollWheelEvent(
            self._source,
            self._quartz.kCGScrollEventUnitLine,
            2,
            delta_y,
            delta_x,
        )
        if event is None:
            raise RuntimeError("Quartz scroll event creation failed")
        set_location = getattr(self._quartz, "CGEventSetLocation", None)
        if point is not None and callable(set_location):
            set_location(event, point)
        return event

    def key_event(self, key: str, *, down: bool):
        code = self.key_code(key)
        if code is None:
            raise RuntimeError("named key is unsupported by Quartz")
        event = self._quartz.CGEventCreateKeyboardEvent(self._source, code, down)
        if event is None:
            raise RuntimeError("Quartz key event creation failed")
        return event

    def unicode_event(self, text: str, *, down: bool):
        text.encode("utf-16-le", "strict")
        event = self._quartz.CGEventCreateKeyboardEvent(self._source, 0, down)
        if event is None:
            raise RuntimeError("Quartz Unicode event creation failed")
        self._quartz.CGEventKeyboardSetUnicodeString(
            event,
            len(text.encode("utf-16-le")) // 2,
            text,
        )
        return event

    def post_event(self, event) -> None:
        preflight = getattr(self._quartz, "CGPreflightPostEventAccess", None)
        if callable(preflight) and not bool(preflight()):
            raise RuntimeError("Quartz event posting is not authorized")
        self._quartz.CGEventPost(self._quartz.kCGHIDEventTap, event)

    def _post(self, event_type, button: MouseButton) -> _SubmissionState:
        try:
            event = self.mouse_event(event_type, self._point, button)
        except RuntimeError:
            return _SubmissionState.NOT_SUBMITTED
        self.post_event(event)
        return _SubmissionState.SUBMITTED

    def move(self, x: int, y: int) -> _SubmissionState:
        self._point = (x, y)
        if self._held_buttons:
            button = next(iter(self._held_buttons))
            event_type = {
                MouseButton.LEFT: self._quartz.kCGEventLeftMouseDragged,
                MouseButton.RIGHT: self._quartz.kCGEventRightMouseDragged,
                MouseButton.MIDDLE: self._quartz.kCGEventOtherMouseDragged,
            }[button]
        else:
            button = MouseButton.LEFT
            event_type = self._quartz.kCGEventMouseMoved
        return self._post(event_type, button)

    def button_down(self, button: MouseButton) -> _SubmissionState:
        event_type = {
            MouseButton.LEFT: self._quartz.kCGEventLeftMouseDown,
            MouseButton.RIGHT: self._quartz.kCGEventRightMouseDown,
            MouseButton.MIDDLE: self._quartz.kCGEventOtherMouseDown,
        }[button]
        result = self._post(event_type, button)
        if result == _SubmissionState.SUBMITTED:
            self._held_buttons.add(button)
        return result

    def button_up(self, button: MouseButton) -> _SubmissionState:
        event_type = {
            MouseButton.LEFT: self._quartz.kCGEventLeftMouseUp,
            MouseButton.RIGHT: self._quartz.kCGEventRightMouseUp,
            MouseButton.MIDDLE: self._quartz.kCGEventOtherMouseUp,
        }[button]
        result = self._post(event_type, button)
        if result == _SubmissionState.SUBMITTED:
            self._held_buttons.discard(button)
        return result

    def scroll(self, amount: int, *, horizontal: bool) -> _SubmissionState:
        event = self.scroll_event(amount if horizontal else 0, 0 if horizontal else amount)
        self.post_event(event)
        return _SubmissionState.SUBMITTED

    def key_down(self, key: str) -> _SubmissionState:
        self.post_event(self.key_event(key, down=True))
        return _SubmissionState.SUBMITTED

    def key_up(self, key: str) -> _SubmissionState:
        self.post_event(self.key_event(key, down=False))
        return _SubmissionState.SUBMITTED

    @property
    def supports_unicode_text(self) -> bool:
        return True

    def text_down(self, utf16_unit: int) -> _SubmissionState:
        self.post_event(self.unicode_event(chr(utf16_unit), down=True))
        return _SubmissionState.SUBMITTED

    def text_up(self, utf16_unit: int) -> _SubmissionState:
        self.post_event(self.unicode_event(chr(utf16_unit), down=False))
        return _SubmissionState.SUBMITTED


class _MacPlannedEvent(NamedTuple):
    kind: str
    event: object
    delay_seconds: float = 0.0
    pointer_position: tuple[int, int] | None = None
    ledger_kind: str | None = None
    ledger_identity: object | None = None
    transition: str | None = None
    existing_hold: bool = False
    modifier: bool = False
    release: Callable[[], bool | None] | None = None
    pointer_state: object | None = None


class _MacPointerState:
    def __init__(self, position: tuple[int, int] | None) -> None:
        self.last_submitted_position = position


class MacQuartzInputExecutor:
    """Plan complete requests, then post explicit Quartz events one at a time."""

    backend_name = "quartz_cgevent"

    def __init__(self, *, backend: _MacQuartzBackend | None = None) -> None:
        self._backend = backend

    def _resolve_backend(self) -> _MacQuartzBackend:
        backend = self._backend
        cache_backend = backend is None
        if backend is None:
            try:
                loaded = _MacQuartzBackend()
            except Exception as exc:
                raise RuntimeError(
                    "the Quartz CGEvent backend is unavailable"
                ) from exc
            if not isinstance(loaded, _MacQuartzBackend):
                raise RuntimeError("the Quartz CGEvent backend is unavailable")
            backend = loaded
        required = (
            "post_event", "mouse_event", "scroll_event", "key_event",
            "unicode_event", "pointer_position",
        )
        if not all(callable(getattr(backend, name, None)) for name in required):
            raise RuntimeError("the Quartz CGEvent backend is unavailable")
        try:
            ready = backend.probe()
        except Exception as exc:
            raise RuntimeError(
                "the Quartz CGEvent backend is unavailable"
            ) from exc
        if not ready:
            raise RuntimeError("the Quartz CGEvent backend is unavailable")
        if cache_backend:
            self._backend = backend
        return backend

    def available(self) -> bool:
        try:
            return self._resolve_backend() is not None
        except Exception:
            return False

    @staticmethod
    def release(session: PhysicalInputSession, absolute_deadline_monotonic_ns: int):
        return session.release(absolute_deadline_monotonic_ns)

    @staticmethod
    def _mouse_type(backend: _MacQuartzBackend, button: MouseButton, action: str):
        q = backend._quartz
        return {
            (MouseButton.LEFT, "down"): q.kCGEventLeftMouseDown,
            (MouseButton.LEFT, "up"): q.kCGEventLeftMouseUp,
            (MouseButton.LEFT, "drag"): q.kCGEventLeftMouseDragged,
            (MouseButton.RIGHT, "down"): q.kCGEventRightMouseDown,
            (MouseButton.RIGHT, "up"): q.kCGEventRightMouseUp,
            (MouseButton.RIGHT, "drag"): q.kCGEventRightMouseDragged,
            (MouseButton.MIDDLE, "down"): q.kCGEventOtherMouseDown,
            (MouseButton.MIDDLE, "up"): q.kCGEventOtherMouseUp,
            (MouseButton.MIDDLE, "drag"): q.kCGEventOtherMouseDragged,
        }[(button, action)]

    def _move_event(
        self, backend, x: int, y: int, *, pointer_state,
        button=None, dragged=False, delay=0.0
    ):
        event_type = (
            self._mouse_type(backend, button, "drag")
            if dragged
            else backend._quartz.kCGEventMouseMoved
        )
        native = backend.mouse_event(event_type, (x, y), button or MouseButton.LEFT)
        return _MacPlannedEvent(
            "pointer_drag" if dragged else "pointer_move",
            native,
            delay,
            (x, y),
            pointer_state=pointer_state,
        )

    def _button_event(
        self, backend, point, button, *, pointer_state, up: bool,
        click_state=1, existing=False
    ):
        action = "up" if up else "down"
        native = backend.mouse_event(self._mouse_type(backend, button, action), point, button, click_state=click_state)
        release = lambda: self._cleanup_button_release(
            backend, button, pointer_state
        )
        return _MacPlannedEvent(
            f"pointer_{action}", native, pointer_position=point,
            ledger_kind="button", ledger_identity=button,
            transition=action, existing_hold=existing, release=release,
            pointer_state=pointer_state,
        )

    def _key_event(self, backend, key: str, *, up: bool, existing=False):
        normalized = backend.normalize_key(key)
        native = backend.key_event(normalized, down=not up)
        release = lambda: self._cleanup_post(backend, backend.key_event(normalized, down=False))
        return _MacPlannedEvent(
            "key_up" if up else "key_down", native,
            ledger_kind="key", ledger_identity=normalized,
            transition="up" if up else "down", existing_hold=existing,
            modifier=backend.is_modifier(normalized), release=release,
        )

    @staticmethod
    def _apply_modifier_flags(backend, planned, active_keys) -> None:
        setter = getattr(backend._quartz, "CGEventSetFlags", None)
        if not callable(setter):
            return
        q = backend._quartz
        masks = {
            "shift": getattr(q, "kCGEventFlagMaskShift", 0),
            "rightshift": getattr(q, "kCGEventFlagMaskShift", 0),
            "control": getattr(q, "kCGEventFlagMaskControl", 0),
            "rightcontrol": getattr(q, "kCGEventFlagMaskControl", 0),
            "option": getattr(q, "kCGEventFlagMaskAlternate", 0),
            "rightoption": getattr(q, "kCGEventFlagMaskAlternate", 0),
            "command": getattr(q, "kCGEventFlagMaskCommand", 0),
            "function": getattr(q, "kCGEventFlagMaskSecondaryFn", 0),
            "capslock": getattr(q, "kCGEventFlagMaskAlphaShift", 0),
        }
        flags = 0
        for key in active_keys:
            flags |= masks.get(key, 0)
        setter(planned.event, flags)

    def _unicode_pair(self, backend, scalar: str, ordinal: int):
        scalar.encode("utf-16-le", "strict")
        ledger = f"text_scalar_{ordinal}"
        release = lambda: self._cleanup_post(backend, backend.unicode_event(scalar, down=False))
        return (
            _MacPlannedEvent("text_down", backend.unicode_event(scalar, down=True), ledger_kind="key", ledger_identity=ledger, transition="down", release=release),
            _MacPlannedEvent("text_up", backend.unicode_event(scalar, down=False), ledger_kind="key", ledger_identity=ledger, transition="up", existing_hold=True),
        )

    @staticmethod
    def _cleanup_post(backend, event) -> bool | None:
        try:
            backend.post_event(event)
            return True
        except Exception:
            return None

    def _cleanup_button_release(
        self, backend, button: MouseButton, pointer_state: _MacPointerState
    ) -> bool | None:
        try:
            point = backend.pointer_position()
        except Exception:
            point = pointer_state.last_submitted_position
        if point is None:
            return None
        try:
            event = backend.mouse_event(
                self._mouse_type(backend, button, "up"), point, button
            )
        except Exception:
            return None
        return self._cleanup_post(backend, event)

    def dispatch_pointer(self, session, request: AdapterPointerRequest, trace: InputExecutionTrace) -> None:
        backend = self._resolve_backend()
        try:
            initial_pointer = backend.pointer_position()
        except Exception:
            initial_pointer = None
        pointer_state = _MacPointerState(initial_pointer)
        op = request.operation
        events: list[_MacPlannedEvent] = []
        if op == PointerOperation.MOVE:
            duration = request.duration_ms / 1000
            end = (request.end_desktop_px.x, request.end_desktop_px.y)
            if duration <= 0:
                events.append(self._move_event(backend, *end, pointer_state=pointer_state))
            else:
                start = backend.pointer_position()
                steps = max(1, math.ceil(duration * 60))
                for index in range(1, steps + 1):
                    events.append(self._move_event(
                        backend,
                        _round_macos_coordinate(start[0] + (end[0] - start[0]) * index / steps),
                        _round_macos_coordinate(start[1] + (end[1] - start[1]) * index / steps),
                        pointer_state=pointer_state,
                        delay=duration / steps,
                    ))
        elif op == PointerOperation.CLICK:
            point = (request.end_desktop_px.x, request.end_desktop_px.y)
            events.append(self._move_event(backend, *point, pointer_state=pointer_state))
            interval = 0 if isinstance(request.interval_ms, UnsetType) else request.interval_ms / 1000
            for index in range(request.click_count):
                down = self._button_event(backend, point, request.button, pointer_state=pointer_state, up=False, click_state=index + 1)
                if index and interval:
                    down = down._replace(delay_seconds=interval)
                events.extend((down, self._button_event(backend, point, request.button, pointer_state=pointer_state, up=True, click_state=index + 1, existing=True)))
        elif op == PointerOperation.MOUSE_DOWN:
            point = (request.end_desktop_px.x, request.end_desktop_px.y)
            events.extend((self._move_event(backend, *point, pointer_state=pointer_state), self._button_event(backend, point, request.button, pointer_state=pointer_state, up=False)))
        elif op == PointerOperation.MOUSE_UP:
            if session.held_button_backend(request.button) != self.backend_name:
                raise RuntimeError("held button belongs to another owner or backend")
            point = backend.pointer_position()
            events.append(self._button_event(backend, point, request.button, pointer_state=pointer_state, up=True, existing=True))
        elif op == PointerOperation.DRAG:
            start = (request.start_desktop_px.x, request.start_desktop_px.y)
            end = (request.end_desktop_px.x, request.end_desktop_px.y)
            events.extend((self._move_event(backend, *start, pointer_state=pointer_state), self._button_event(backend, start, request.button, pointer_state=pointer_state, up=False)))
            delay = request.duration_ms / 1000 / request.steps
            for index in range(1, request.steps + 1):
                point = (
                    _round_macos_coordinate(start[0] + (end[0] - start[0]) * index / request.steps),
                    _round_macos_coordinate(start[1] + (end[1] - start[1]) * index / request.steps),
                )
                events.append(self._move_event(backend, *point, pointer_state=pointer_state, button=request.button, dragged=True, delay=delay))
            events.append(self._button_event(backend, end, request.button, pointer_state=pointer_state, up=True, existing=True))
        elif op == PointerOperation.SCROLL:
            point = (request.end_desktop_px.x, request.end_desktop_px.y)
            dx = 0 if isinstance(request.scroll_delta_x, UnsetType) else request.scroll_delta_x
            dy = 0 if isinstance(request.scroll_delta_y, UnsetType) else request.scroll_delta_y
            events.extend((self._move_event(backend, *point, pointer_state=pointer_state), _MacPlannedEvent("scroll", backend.scroll_event(dx, dy, point=point), pointer_position=point, pointer_state=pointer_state)))
        else:
            raise RuntimeError("unsupported Quartz pointer operation")
        self._submit(session, trace, events, backend)
        if any(event.pointer_position is not None for event in events):
            expected = next(
                event.pointer_position
                for event in reversed(events)
                if event.pointer_position is not None
            )
            # CGEventPost queues events; cursor readback can precede delivery.
            # Poll observations only, never replay an already submitted action.
            readback_deadline = time.monotonic() + 0.1
            while True:
                session.checkpoint()
                try:
                    trace.final_cursor_position = backend.pointer_position()
                except Exception:
                    trace.final_cursor_position = None
                    trace.system_pointer_moved = None
                    trace.native_error_category = "cursor_readback_unavailable"
                    return
                if trace.final_cursor_position == expected or time.monotonic() >= readback_deadline:
                    break
                _sleep_with_checkpoints(session, min(0.005, max(0.0, readback_deadline - time.monotonic())))
            trace.system_pointer_moved = (
                None if initial_pointer is None
                else trace.final_cursor_position != initial_pointer
            )
            if trace.final_cursor_position != expected:
                trace.native_error_category = "cursor_readback_mismatch"

    def dispatch_keyboard(self, session, request: AdapterKeyboardRequest, trace: InputExecutionTrace) -> None:
        backend = self._resolve_backend()
        events: list[_MacPlannedEvent] = []
        if request.operation == KeyboardOperation.TYPE_TEXT:
            controls = {"\b": "backspace", "\t": "tab", "\n": "enter", "\r": "enter", "\x1b": "escape"}
            for index, scalar in enumerate(request.text):
                scalar.encode("utf-16-le", "strict")
                if scalar in controls:
                    pair = [self._key_event(backend, controls[scalar], up=False), self._key_event(backend, controls[scalar], up=True, existing=True)]
                else:
                    pair = list(self._unicode_pair(backend, scalar, index))
                if index and request.interval_ms:
                    pair[0] = pair[0]._replace(delay_seconds=request.interval_ms / 1000)
                events.extend(pair)
        elif request.operation == KeyboardOperation.KEY_PRESS:
            for index in range(request.presses):
                down = self._key_event(backend, request.key, up=False)
                if index and request.interval_ms:
                    down = down._replace(delay_seconds=request.interval_ms / 1000)
                events.extend((down, self._key_event(backend, request.key, up=True, existing=True)))
        elif request.operation == KeyboardOperation.HOTKEY:
            normalized = [backend.normalize_key(key) for key in request.keys]
            if len(set(normalized)) != len(normalized):
                raise RuntimeError("duplicate simultaneous hotkey")
            active: list[str] = []
            for key in normalized:
                planned = self._key_event(backend, key, up=False)
                if events:
                    planned = planned._replace(delay_seconds=0.005)
                if backend.is_modifier(key):
                    active.append(key)
                self._apply_modifier_flags(backend, planned, active)
                events.append(planned)
            for key in reversed(normalized):
                if backend.is_modifier(key):
                    active.remove(key)
                planned = self._key_event(backend, key, up=True, existing=True)
                planned = planned._replace(delay_seconds=0.005)
                self._apply_modifier_flags(backend, planned, active)
                events.append(planned)
        elif request.operation == KeyboardOperation.HOLD_KEY:
            events.extend((self._key_event(backend, request.key, up=False), self._key_event(backend, request.key, up=True, existing=True)._replace(delay_seconds=request.duration_ms / 1000)))
        elif request.operation == KeyboardOperation.PASTE:
            raise RuntimeError("clipboard paste is unsupported")
        else:
            raise RuntimeError("unsupported Quartz keyboard operation")
        self._submit(session, trace, events, backend)

    def _submit(self, session, trace, events, backend) -> None:
        trace.backend_name = self.backend_name
        if not events:
            return
        for planned in events:
            if planned.delay_seconds:
                _sleep_with_checkpoints(session, planned.delay_seconds)
            session.checkpoint()
            with session.native_dispatch():
                self._prepare_ledger(session, planned)
                trace.call_started = True
                trace.call_returned = False
                try:
                    backend.post_event(planned.event)
                except Exception as exc:
                    self._settle_ledger(session, planned, False, uncertain=True)
                    trace.provider_accepted = None
                    trace.native_error_category = type(exc).__name__[:128]
                    trace.record_attempt(planned.kind, None)
                    raise
                self._settle_ledger(session, planned, True, uncertain=False)
                if (
                    planned.pointer_position is not None
                    and planned.pointer_state is not None
                ):
                    planned.pointer_state.last_submitted_position = (
                        planned.pointer_position
                    )
                trace.call_returned = True
                trace.provider_accepted = True
                trace.record_attempt(planned.kind, True)
            session.checkpoint()

    def _prepare_ledger(self, session, event) -> None:
        if event.transition != "down":
            return
        if event.ledger_kind == "button":
            session.reserve_button_down(event.ledger_identity, backend=self.backend_name, release=event.release)
        elif event.ledger_kind == "key":
            session.reserve_key_down(event.ledger_identity, backend=self.backend_name, release=event.release, modifier=event.modifier, diagnostic_key="text_key" if str(event.ledger_identity).startswith("text_scalar_") else None)

    @staticmethod
    def _settle_ledger(session, event, submitted: bool, *, uncertain: bool) -> None:
        if event.transition == "down":
            if event.ledger_kind == "button":
                (session.mark_button_down_uncertain if uncertain else session.confirm_button_down)(event.ledger_identity)
            elif event.ledger_kind == "key":
                (session.mark_key_down_uncertain if uncertain else session.confirm_key_down)(event.ledger_identity)
        elif event.transition == "up" and submitted:
            if event.ledger_kind == "button":
                session.record_button_up(event.ledger_identity)
            elif event.ledger_kind == "key":
                session.record_key_up(event.ledger_identity)


_BACKEND_FACTORIES: dict[str, Callable[[], _InputBackend]] = {
    "ydotool_wtype": _LinuxYdotoolWtypeBackend,
    "pyautogui": _PyAutoGUIBackend,
    "sendinput": _WindowsSendInputBackend,
    "xlib_xtest": _LinuxXTestBackend,
    "quartz": _MacQuartzBackend,
}
_BACKEND_CACHE: dict[str, _InputBackend] = {}
_BACKEND_CACHE_GUARD = threading.RLock()

_BACKEND_ORDER = {
    "Windows": {
        "move": ("pyautogui",),
        "scroll": ("pyautogui",),
        "click": ("sendinput", "pyautogui"),
        "mouse_down": ("sendinput", "pyautogui"),
        "mouse_up": ("sendinput", "pyautogui"),
        "drag": ("sendinput", "pyautogui"),
        "key_press": ("sendinput", "pyautogui"),
        "hotkey": ("sendinput", "pyautogui"),
        "hold_key": ("sendinput", "pyautogui"),
        "type": ("sendinput", "pyautogui"),
    },
    
    "Linux": {
        "move": ("ydotool_wtype", "pyautogui"),
        "scroll": ("pyautogui",),
        "click": ("ydotool_wtype", "xlib_xtest", "pyautogui"),
        "mouse_down": ("ydotool_wtype", "xlib_xtest", "pyautogui"),
        "mouse_up": ("ydotool_wtype", "xlib_xtest", "pyautogui"),
        "drag": ("ydotool_wtype", "xlib_xtest", "pyautogui"),
        "key_press": ("ydotool_wtype", "pyautogui"),
        "hotkey": ("ydotool_wtype", "pyautogui"),
        "hold_key": ("ydotool_wtype", "pyautogui"),
        "type": ("ydotool_wtype", "pyautogui"),
    },
    "Darwin": {
        "move": ("pyautogui",),
        "scroll": ("pyautogui",),
        "click": ("pyautogui",),
        "mouse_down": ("pyautogui",),
        "mouse_up": ("pyautogui",),
        "drag": ("quartz", "pyautogui"),
        "key_press": ("pyautogui",),
        "hotkey": ("pyautogui",),
        "hold_key": ("pyautogui",),
        "type": ("pyautogui",),
    },
}
_DEFAULT_BACKEND_ORDER = {
    operation: ("pyautogui",)
    for operation in (
        "move",
        "scroll",
        "click",
        "mouse_down",
        "mouse_up",
        "drag",
        "key_press",
        "hotkey",
        "hold_key",
        "type",
    )
}


def _operation_order(operation: str) -> tuple[str, ...]:
    return _BACKEND_ORDER.get(platform.system(), _DEFAULT_BACKEND_ORDER)[operation]


def _load_backend(name: str) -> _InputBackend | None:
    with _BACKEND_CACHE_GUARD:
        cached = _BACKEND_CACHE.get(name)
        if cached is not None:
            try:
                live = cached.probe()
            except Exception:
                live = False
            if live:
                return cached
            _BACKEND_CACHE.pop(name, None)
            close = getattr(cached, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass
        try:
            backend = _BACKEND_FACTORIES[name]()
            if not backend.probe():
                return None
        except Exception as exc:
            logger.debug(
                "Physical input backend probe failed: backend=%s error=%s",
                name,
                type(exc).__name__,
            )
            return None
        _BACKEND_CACHE[name] = backend
        return backend


def _select_backend(
    operation: str,
    *,
    keys: tuple[str, ...] = (),
    text: str | None = None,
    required_backend: str | None = None,
) -> _InputBackend:
    names = (
        (required_backend,)
        if required_backend is not None
        else _operation_order(operation)
    )
    for name in names:
        backend = _load_backend(name)
        if backend is not None and backend.supports(operation, keys=keys, text=text):
            return backend
    raise RuntimeError("no physical input backend is available for this operation")


def _require_pyautogui_backend() -> _InputBackend:
    backend = _load_backend("pyautogui")
    if backend is None:
        raise RuntimeError("PyAutoGUI screen access is unavailable")
    return backend


def _require_owned_backend(name: str) -> _InputBackend:
    """Resolve an owner-held backend without probing or switching it."""

    with _BACKEND_CACHE_GUARD:
        backend = _BACKEND_CACHE.get(name)
    if backend is None:
        raise RuntimeError("the owner-held physical input backend is unavailable")
    return backend


def get_screen_size() -> tuple[int, int]:
    return _require_pyautogui_backend().screen_size()


def get_pointer_position() -> tuple[int, int]:
    return _require_pyautogui_backend().pointer_position()


def get_physical_input_lock_status() -> dict[str, object]:
    status = physical_input_authority.status()
    return {
        "locked": status["locked"],
        "waiters": status["queue_depth"],
        "queue_depth": status["queue_depth"],
        "owner_present": status["owner_present"],
        "held_key_count": status["held_key_count"],
        "held_button_count": status["held_button_count"],
        "cleanup_unknown": status["cleanup_unknown"],
    }


def get_input_backend_status() -> dict[str, object]:
    """Probe backend availability and selection without emitting input."""

    loaded_backends = {
        name: _load_backend(name)
        for name in ("ydotool_wtype", "sendinput", "xlib_xtest", "quartz", "pyautogui")
    }
    availability = {
        name: backend is not None for name, backend in loaded_backends.items()
    }
    operation_order = {
        operation: list(_operation_order(operation))
        for operation in _DEFAULT_BACKEND_ORDER
    }

    def selected(operation: str) -> str | None:
        probe_keys = (
            ("ctrl", "a")
            if operation == "hotkey"
            else ("a",)
            if operation in {"key_press", "hold_key"}
            else ()
        )
        probe_text = "a" if operation == "type" else None
        for name in operation_order[operation]:
            backend = loaded_backends[name]
            if backend is not None and backend.supports(
                operation,
                keys=probe_keys,
                text=probe_text,
            ):
                return name
        return None

    operation_available = {
        operation: selected(operation) is not None
        for operation in operation_order
    }
    desktop_available = resolve_desktop_resource_key() is not None
    mouse_available = desktop_available and all(
        operation_available[name] for name in ("move", "scroll", "click", "drag")
    )
    keyboard_available = desktop_available and all(
        operation_available[name]
        for name in ("key_press", "hotkey", "hold_key", "type")
    )
    if platform.system() == "Darwin" and availability["quartz"]:
        quartz = loaded_backends["quartz"]
        mouse_available = desktop_available and all(
            quartz.supports(name)
            for name in ("move", "scroll", "click", "drag")
        )
        keyboard_available = desktop_available and all(
            quartz.supports(name, keys=keys, text=text)
            for name, keys, text in (
                ("key_press", ("a",), None),
                ("hotkey", ("command", "a"), None),
                ("hold_key", ("shift",), None),
                ("type", (), "a"),
            )
        )
    return {
        "mouse_available": mouse_available,
        "keyboard_available": keyboard_available,
        "selected_pointer_backend": selected("click"),
        "selected_keyboard_backend": selected("key_press"),
        "backend_selection_order": operation_order,
        "sendinput_available": availability["sendinput"],
        "xtest_available": availability["xlib_xtest"],
        "quartz_available": availability["quartz"],
        "pyautogui_available": availability["pyautogui"],
    }


class _Sequence:
    def __init__(
        self,
        session: PhysicalInputSession,
        backend: _InputBackend,
        trace: InputExecutionTrace | None = None,
    ) -> None:
        self.session = session
        self.backend = backend
        self.trace = trace or InputExecutionTrace()
        self.trace.backend_name = backend.name
        self.emitted_event_count = 0

    def _raise_for_result(self, result: _SubmissionState) -> None:
        if result != _SubmissionState.SUBMITTED:
            self.trace.fail(result)
            raise _InputSubmissionError(result)

    def _invoke(
        self,
        emitter: Callable[[], _SubmissionState],
        *,
        kind: str,
        pointer_position: tuple[int, int] | None = None,
        prepare: Callable[[], None] | None = None,
        settle: Callable[[_SubmissionState], None] | None = None,
    ) -> _SubmissionState:
        with self.session.native_dispatch():
            if prepare is not None:
                prepare()
            self.trace.begin(self.backend.name)
            try:
                result = emitter()
            except _InputSubmissionError as exc:
                result = exc.state
            except Exception:
                result = _SubmissionState.UNKNOWN
            if settle is not None:
                settle(result)
            self.trace.record(
                kind=kind,
                state=result,
                pointer_position=pointer_position,
            )
            if result == _SubmissionState.SUBMITTED:
                self.emitted_event_count += 1
        self.session.checkpoint()
        return result

    def move(self, x: int, y: int) -> None:
        self.session.checkpoint()
        try:
            previous_position = self.backend.pointer_position()
        except Exception:
            previous_position = None
        result = self._invoke(
            lambda: self.backend.move(x, y),
            kind="pointer_move",
        )
        self._raise_for_result(result)
        try:
            final_position = self.backend.pointer_position()
        except Exception:
            final_position = None
        if final_position is None:
            return
        self.trace.final_cursor_position = final_position
        if previous_position is not None:
            self.trace.system_pointer_moved = (
                self.trace.system_pointer_moved is True
                or final_position != previous_position
            )

    def button_down(self, button: MouseButton) -> None:
        self.session.checkpoint()

        def prepare() -> None:
            self.session.reserve_button_down(
                button,
                backend=self.backend.name,
                release=_release_button_callback(self.backend, button),
            )

        def settle(result: _SubmissionState) -> None:
            if result == _SubmissionState.SUBMITTED:
                self.session.confirm_button_down(button)
            elif result == _SubmissionState.NOT_SUBMITTED:
                self.session.discard_button_down(button)
            else:
                self.session.mark_button_down_uncertain(button)

        result = self._invoke(
            lambda: self.backend.button_down(button),
            kind="button_down",
            prepare=prepare,
            settle=settle,
        )
        if result == _SubmissionState.SUBMITTED:
            return
        self._raise_for_result(result)

    def button_up(self, button: MouseButton) -> None:
        self.session.checkpoint()
        result = self._invoke(
            lambda: self.backend.button_up(button),
            kind="button_up",
            settle=(
                lambda outcome: self.session.record_button_up(button)
                if outcome == _SubmissionState.SUBMITTED
                else None
            ),
        )
        if result == _SubmissionState.SUBMITTED:
            return
        self._raise_for_result(result)

    def key_down(
        self,
        key: str,
        *,
        diagnostic_key: str | None = None,
        release_key: str | None = None,
        modifier: bool | None = None,
    ) -> None:
        self.session.checkpoint()
        native_key = release_key or key

        def prepare() -> None:
            self.session.reserve_key_down(
                key,
                backend=self.backend.name,
                release=_release_key_callback(self.backend, native_key),
                diagnostic_key=diagnostic_key,
                modifier=modifier,
            )

        def settle(result: _SubmissionState) -> None:
            if result == _SubmissionState.SUBMITTED:
                self.session.confirm_key_down(key)
            elif result == _SubmissionState.NOT_SUBMITTED:
                self.session.discard_key_down(key)
            else:
                self.session.mark_key_down_uncertain(key)

        result = self._invoke(
            lambda: self.backend.key_down(native_key),
            kind="key_down",
            prepare=prepare,
            settle=settle,
        )
        if result == _SubmissionState.SUBMITTED:
            return
        self._raise_for_result(result)

    def key_up(self, key: str, *, native_key: str | None = None) -> None:
        self.session.checkpoint()
        result = self._invoke(
            lambda: self.backend.key_up(native_key or key),
            kind="key_up",
            settle=(
                lambda outcome: self.session.record_key_up(key)
                if outcome == _SubmissionState.SUBMITTED
                else None
            ),
        )
        if result == _SubmissionState.SUBMITTED:
            return
        self._raise_for_result(result)

    def text_down(self, ledger_key: str, utf16_unit: int) -> None:
        self.session.checkpoint()

        def prepare() -> None:
            self.session.reserve_key_down(
                ledger_key,
                backend=self.backend.name,
                release=_release_text_callback(self.backend, utf16_unit),
                modifier=False,
                diagnostic_key="text_key",
            )

        def settle(result: _SubmissionState) -> None:
            if result == _SubmissionState.SUBMITTED:
                self.session.confirm_key_down(ledger_key)
            elif result == _SubmissionState.NOT_SUBMITTED:
                self.session.discard_key_down(ledger_key)
            else:
                self.session.mark_key_down_uncertain(ledger_key)

        result = self._invoke(
            lambda: self.backend.text_down(utf16_unit),
            kind="text_key_down",
            prepare=prepare,
            settle=settle,
        )
        if result == _SubmissionState.SUBMITTED:
            return
        self._raise_for_result(result)

    def text_up(self, ledger_key: str, utf16_unit: int) -> None:
        self.session.checkpoint()
        result = self._invoke(
            lambda: self.backend.text_up(utf16_unit),
            kind="text_key_up",
            settle=(
                lambda outcome: self.session.record_key_up(ledger_key)
                if outcome == _SubmissionState.SUBMITTED
                else None
            ),
        )
        if result == _SubmissionState.SUBMITTED:
            return
        self._raise_for_result(result)

    def scroll(self, amount: int, *, horizontal: bool) -> None:
        if getattr(self.backend, "scroll_button_pairs", False):
            direction = 1 if amount > 0 else -1
            axis = "horizontal" if horizontal else "vertical"
            for _ in range(abs(amount)):
                for pressed, phase in (
                    (True, "button_press"),
                    (False, "button_release"),
                ):
                    self.session.checkpoint()
                    result = self._invoke(
                        lambda pressed=pressed: self.backend.scroll_button(
                            direction,
                            horizontal=horizontal,
                            pressed=pressed,
                        ),
                        kind=f"{axis}_scroll_{phase}",
                    )
                    self._raise_for_result(result)
            return

        self.session.checkpoint()
        result = self._invoke(
            lambda: self.backend.scroll(amount, horizontal=horizontal),
            kind="horizontal_scroll" if horizontal else "vertical_scroll",
        )
        self._raise_for_result(result)

    def result(self) -> InputExecutionResult:
        return InputExecutionResult(
            backend_name=self.backend.name,
            emitted_event_count=self.emitted_event_count,
        )

    def complete(self) -> InputExecutionResult:
        self.trace.complete()
        return self.result()


def _cleanup_result(result: _SubmissionState) -> bool | None:
    if result == _SubmissionState.SUBMITTED:
        return True
    if result == _SubmissionState.NOT_SUBMITTED:
        return False
    return None


def _release_button_callback(backend: _InputBackend, button: MouseButton):
    def release() -> bool | None:
        try:
            return _cleanup_result(backend.button_up(button))
        except Exception as exc:
            logger.warning(
                "Physical-input button cleanup failed: error=%s",
                type(exc).__name__,
            )
            return None

    return release


def _release_key_callback(backend: _InputBackend, key: str):
    def release() -> bool | None:
        try:
            return _cleanup_result(backend.key_up(key))
        except Exception as exc:
            logger.warning(
                "Physical-input key cleanup failed: error=%s",
                type(exc).__name__,
            )
            return None

    return release


def _release_text_callback(backend: _InputBackend, utf16_unit: int):
    def release() -> bool | None:
        try:
            return _cleanup_result(backend.text_up(utf16_unit))
        except Exception as exc:
            logger.warning(
                "Physical-input text-key cleanup failed: error=%s",
                type(exc).__name__,
            )
            return None

    return release


def _release_text_units_callback(
    backend: _WindowsSendInputBackend,
    utf16_units: tuple[int, ...],
):
    """Conservatively release any Unicode unit a failed batch may hold."""

    unique_units = tuple(dict.fromkeys(utf16_units))

    def release() -> bool | None:
        outcome: bool | None = True
        for unit in unique_units:
            try:
                current = _cleanup_result(backend.text_up(unit))
            except Exception as exc:
                logger.warning(
                    "Physical-input Unicode cleanup failed: error=%s",
                    type(exc).__name__,
                )
                current = None
            if current is None:
                outcome = None
            elif current is False and outcome is True:
                outcome = False
        return outcome

    return release


def _sleep_with_checkpoints(session: PhysicalInputSession, seconds: float) -> None:
    end = time.monotonic() + max(0.0, seconds)
    _sleep_until_with_checkpoints(session, end)


def _sleep_until_with_checkpoints(
    session: PhysicalInputSession,
    end: float,
) -> None:
    while True:
        session.checkpoint()
        remaining = end - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(remaining, 0.01))


def _utf16_units(character: str) -> tuple[int, ...]:
    encoded = character.encode("utf-16-le")
    return tuple(
        int.from_bytes(encoded[index : index + 2], "little")
        for index in range(0, len(encoded), 2)
    )


def execute_move(
    session: PhysicalInputSession,
    *,
    x: int,
    y: int,
    duration_seconds: float = 0.0,
    trace: InputExecutionTrace | None = None,
    required_backend: str | None = None,
) -> InputExecutionResult:
    backend = _select_backend("move", required_backend=required_backend)
    sequence = _Sequence(
        session,
        backend,
        trace,
    )
    duration = max(0.0, duration_seconds)
    if duration == 0:
        sequence.move(x, y)
        return sequence.complete()

    session.checkpoint()
    try:
        start_x, start_y = backend.pointer_position()
    except Exception:
        _sleep_with_checkpoints(session, duration)
        sequence.move(x, y)
        return sequence.complete()

    steps = max(1, math.ceil(duration * 60))
    started = time.monotonic()
    for index in range(1, steps + 1):
        _sleep_until_with_checkpoints(
            session,
            started + duration * index / steps,
        )
        next_x = round(start_x + (x - start_x) * index / steps)
        next_y = round(start_y + (y - start_y) * index / steps)
        sequence.move(next_x, next_y)
    return sequence.complete()


def execute_click(
    session: PhysicalInputSession,
    *,
    x: int,
    y: int,
    button: MouseButton = MouseButton.LEFT,
    count: int = 1,
    interval_seconds: float = 0.1,
    trace: InputExecutionTrace | None = None,
    required_backend: str | None = None,
) -> InputExecutionResult:
    sequence = _Sequence(
        session,
        _select_backend("click", required_backend=required_backend),
        trace,
    )
    sequence.move(x, y)
    for index in range(count):
        sequence.button_down(button)
        sequence.button_up(button)
        if index + 1 < count:
            _sleep_with_checkpoints(session, interval_seconds)
    return sequence.complete()


def execute_mouse_down(
    session: PhysicalInputSession,
    *,
    x: int,
    y: int,
    button: MouseButton = MouseButton.LEFT,
    trace: InputExecutionTrace | None = None,
    required_backend: str | None = None,
) -> InputExecutionResult:
    sequence = _Sequence(
        session,
        _select_backend("mouse_down", required_backend=required_backend),
        trace,
    )
    sequence.move(x, y)
    sequence.button_down(button)
    return sequence.complete()


def execute_mouse_up(
    session: PhysicalInputSession,
    *,
    button: MouseButton = MouseButton.LEFT,
    trace: InputExecutionTrace | None = None,
) -> InputExecutionResult:
    backend_name = session.held_button_backend(button)
    sequence = _Sequence(
        session,
        _require_owned_backend(backend_name),
        trace,
    )
    sequence.button_up(button)
    return sequence.complete()


def execute_drag(
    session: PhysicalInputSession,
    *,
    start_x: int,
    start_y: int,
    end_x: int,
    end_y: int,
    duration_seconds: float,
    button: MouseButton = MouseButton.LEFT,
    steps: int = 20,
    trace: InputExecutionTrace | None = None,
    required_backend: str | None = None,
) -> InputExecutionResult:
    sequence = _Sequence(
        session,
        _select_backend("drag", required_backend=required_backend),
        trace,
    )
    step_count = max(1, steps)
    sequence.move(start_x, start_y)
    sequence.button_down(button)
    step_delay = max(0.0, duration_seconds) / step_count
    for index in range(1, step_count + 1):
        x = round(start_x + (end_x - start_x) * index / step_count)
        y = round(start_y + (end_y - start_y) * index / step_count)
        sequence.move(x, y)
        if step_delay:
            _sleep_with_checkpoints(session, step_delay)
    sequence.button_up(button)
    return sequence.complete()


def execute_scroll(
    session: PhysicalInputSession,
    *,
    x: int,
    y: int,
    delta_x: int,
    delta_y: int,
    trace: InputExecutionTrace | None = None,
    required_backend: str | None = None,
) -> InputExecutionResult:
    backend = _select_backend("scroll", required_backend=required_backend)
    sequence = _Sequence(
        session,
        backend,
        trace,
    )
    sequence.move(x, y)
    if delta_y:
        sequence.scroll(delta_y, horizontal=False)
    if delta_x:
        sequence.scroll(delta_x, horizontal=True)
    return sequence.complete()


def execute_key_press(
    session: PhysicalInputSession,
    *,
    key: str,
    presses: int = 1,
    interval_seconds: float = 0.0,
    trace: InputExecutionTrace | None = None,
    required_backend: str | None = None,
) -> InputExecutionResult:
    sequence = _Sequence(
        session,
        _select_backend(
            "key_press",
            keys=(key,),
            required_backend=required_backend,
        ),
        trace,
    )
    for index in range(presses):
        sequence.key_down(key)
        sequence.key_up(key)
        if index + 1 < presses and interval_seconds:
            _sleep_with_checkpoints(session, interval_seconds)
    return sequence.complete()


def execute_hotkey(
    session: PhysicalInputSession,
    *,
    keys: list[str],
    trace: InputExecutionTrace | None = None,
    required_backend: str | None = None,
) -> InputExecutionResult:
    sequence = _Sequence(
        session,
        _select_backend(
            "hotkey",
            keys=tuple(keys),
            required_backend=required_backend,
        ),
        trace,
    )
    acquired: list[str] = []
    for key in keys:
        sequence.key_down(key)
        acquired.append(key)
    for key in reversed(acquired):
        sequence.key_up(key)
    return sequence.complete()


def execute_hold_key(
    session: PhysicalInputSession,
    *,
    key: str,
    duration_seconds: float,
    trace: InputExecutionTrace | None = None,
    required_backend: str | None = None,
) -> InputExecutionResult:
    sequence = _Sequence(
        session,
        _select_backend(
            "hold_key",
            keys=(key,),
            required_backend=required_backend,
        ),
        trace,
    )
    sequence.key_down(key)
    _sleep_with_checkpoints(session, duration_seconds)
    sequence.key_up(key)
    return sequence.complete()


def execute_type_text(
    session: PhysicalInputSession,
    *,
    text: str,
    interval_seconds: float = 0.0,
    trace: InputExecutionTrace | None = None,
    required_backend: str | None = None,
) -> InputExecutionResult:
    backend = _select_backend(
        "type",
        text=text,
        required_backend=required_backend,
    )
    sequence = _Sequence(session, backend, trace)
    control_keys = {
        "\b": "backspace",
        "\t": "tab",
        "\n": "enter",
        "\r": "enter",
        "\x1b": "esc",
    }
    shifted_keys = {
        "~": "`",
        "!": "1",
        "@": "2",
        "#": "3",
        "$": "4",
        "%": "5",
        "^": "6",
        "&": "7",
        "*": "8",
        "(": "9",
        ")": "0",
        "_": "-",
        "+": "=",
        "{": "[",
        "}": "]",
        "|": "\\",
        ":": ";",
        '"': "'",
        "<": ",",
        ">": ".",
        "?": "/",
    }
    planned_characters: list[tuple[str | None, bool, tuple[int, ...]]] = []
    for character in text:
        native_key = control_keys.get(character)
        shifted = character.isascii() and character.isalpha() and character.isupper()
        if not backend.supports_unicode_text and character in shifted_keys:
            shifted = True
            native_key = shifted_keys[character]
        if native_key is None and character.isascii() and (
            character.isalnum() or character == " "
        ):
            native_key = character.lower() if shifted else character
        utf16_units: tuple[int, ...] = ()
        if native_key is None and backend.supports_unicode_text:
            utf16_units = _utf16_units(character)
        elif native_key is None:
            native_key = character
        planned_characters.append((native_key, shifted, utf16_units))
    for character_index, (native_key, shifted, utf16_units) in enumerate(
        planned_characters
    ):
        if shifted:
            sequence.key_down(
                "text_shift",
                diagnostic_key="text_modifier",
                release_key="shift",
                modifier=True,
            )

        if native_key is not None:
            sequence.key_down(
                f"text_key_{character_index}",
                diagnostic_key="text_key",
                release_key=native_key,
            )
            sequence.key_up(
                f"text_key_{character_index}",
                native_key=native_key,
            )
        else:
            for unit_index, utf16_unit in enumerate(utf16_units):
                ledger_key = f"text_unit_{character_index}_{unit_index}"
                sequence.text_down(ledger_key, utf16_unit)
                sequence.text_up(ledger_key, utf16_unit)

        if shifted:
            sequence.key_up("text_shift", native_key="shift")
        if character_index + 1 < len(planned_characters) and interval_seconds:
            _sleep_with_checkpoints(session, interval_seconds)
    return sequence.complete()
