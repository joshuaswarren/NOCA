import ast
import base64
import copy
import hashlib
import importlib.util
import logging
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock


REPO_ROOT = Path(__file__).resolve().parents[2]
COMPUTER_INTERACTION_ROOT = REPO_ROOT / "computer_controller"

from computer_controller.contracts.outcomes import CleanupStatus
from computer_controller.contracts.scalars import MouseButton
from computer_controller.contracts.scheduler import PhysicalInputAcquire
from computer_controller.core.physical_input import (
    CancellationState,
    PhysicalInputAuthority,
    PhysicalInputCancelled,
    PhysicalInputDeadlineExceeded,
    PhysicalInputTokenError,
    PhysicalInputUnavailable,
    resolve_desktop_resource_key,
)


def load_input_controller():
    path = COMPUTER_INTERACTION_ROOT / "services" / "input_controller.py"
    spec = importlib.util.spec_from_file_location(
        "computer_interaction_input_controller_verification",
        path,
    )
    if spec is None or spec.loader is None:
        raise AssertionError(f"Unable to load module spec from {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


input_controller = load_input_controller()


class MutableClock:
    def __init__(self, value=1_000_000_000):
        self.value = value
        self.lock = threading.Lock()

    def __call__(self):
        with self.lock:
            return self.value

    def advance(self, amount):
        with self.lock:
            self.value += amount


def acquire_request(key="desktop:test", owner="owner_test", deadline=None):
    if deadline is None:
        deadline = time.monotonic_ns() + 10_000_000_000
    return PhysicalInputAcquire(
        contract_version=1,
        lease_id="lease_test",
        desktop_resource_key=key,
        owner_id=owner,
        absolute_deadline_monotonic_ns=deadline,
    )


class FakeBackend:
    supports_unicode_text = False

    def __init__(
        self,
        *,
        name="pyautogui",
        ready=True,
        fail=None,
        result=None,
    ):
        self.name = name
        self.ready = ready
        self.events = []
        self.fail = fail
        self.result = result or {}

    def probe(self):
        return self.ready

    def supports(self, operation, *, keys=(), text=None):
        del operation, keys, text
        return True

    def _event(self, name, *values):
        self.events.append((name, *values))
        occurrence = len([event for event in self.events if event[0] == name])
        if self.fail == (name, occurrence):
            raise RuntimeError("synthetic backend fault")
        return self.result.get(
            (name, occurrence),
            input_controller._SubmissionState.SUBMITTED,
        )

    def screen_size(self):
        return 1920, 1080

    def pointer_position(self):
        return 10, 20

    def move(self, x, y):
        return self._event("move", x, y)

    def button_down(self, button):
        return self._event("mouse_down", button.value)

    def button_up(self, button):
        return self._event("mouse_up", button.value)

    def key_down(self, key):
        return self._event("key_down", key)

    def key_up(self, key):
        return self._event("key_up", key)

    def scroll(self, amount, *, horizontal):
        return self._event("hscroll" if horizontal else "scroll", amount)

    def text_down(self, utf16_unit):
        return self._event("text_down", utf16_unit)

    def text_up(self, utf16_unit):
        return self._event("text_up", utf16_unit)


class PhysicalInputAuthorityTests(unittest.TestCase):
    def test_pending_reservations_require_native_dispatch_ownership(self):
        authority = PhysicalInputAuthority()
        session = authority.acquire(acquire_request())
        with self.assertRaises(PhysicalInputTokenError):
            session.reserve_button_down(
                MouseButton.LEFT,
                backend="synthetic",
                release=lambda: True,
            )
        with self.assertRaises(PhysicalInputTokenError):
            session.reserve_key_down(
                "shift",
                backend="synthetic",
                release=lambda: True,
            )
        session.release()

    def test_readiness_is_false_while_input_is_held(self):
        authority = PhysicalInputAuthority()
        session = authority.acquire(acquire_request())
        session.record_key_down(
            "shift",
            backend="synthetic",
            release=lambda: True,
        )
        self.assertFalse(authority.status()["ready"])
        cleanup = session.release()
        self.assertEqual(cleanup.status, CleanupStatus.COMPLETED)
        self.assertTrue(authority.status()["ready"])

    def test_acquisition_has_no_host_port_probe(self):
        authority = PhysicalInputAuthority()
        with mock.patch(
            "socket.create_connection",
            side_effect=AssertionError("host port probing is forbidden"),
        ):
            authority.acquire(acquire_request()).release()
        self.assertTrue(authority.status()["ready"])

    def test_desktop_identity_is_platform_specific_and_required(self):
        self.assertEqual(
            resolve_desktop_resource_key(
                platform_name="Linux",
                env={"DISPLAY": ":9"},
            ),
            "desktop:x11%3A%3A9",
        )
        self.assertIsNone(
            resolve_desktop_resource_key(platform_name="Linux", env={})
        )
        self.assertIsNone(
            resolve_desktop_resource_key(platform_name="Plan9", env={})
        )

    def test_same_desktop_sequences_do_not_overlap(self):
        authority = PhysicalInputAuthority()
        active = 0
        maximum = 0
        guard = threading.Lock()
        barrier = threading.Barrier(3)
        errors = []

        def run(index):
            nonlocal active, maximum
            try:
                barrier.wait()
                session = authority.acquire(
                    acquire_request(owner=f"owner_{index}", deadline=time.monotonic_ns() + 2_000_000_000)
                )
                try:
                    with guard:
                        active += 1
                        maximum = max(maximum, active)
                    time.sleep(0.03)
                    with guard:
                        active -= 1
                finally:
                    session.release()
            except BaseException as exc:
                with guard:
                    errors.append(exc)

        threads = [threading.Thread(target=run, args=(index,)) for index in range(2)]
        for thread in threads:
            thread.start()
        barrier.wait()
        for thread in threads:
            thread.join(2)
        self.assertEqual(errors, [])
        self.assertEqual(maximum, 1)
        self.assertTrue(all(not thread.is_alive() for thread in threads))

    def test_separate_desktops_can_overlap(self):
        authority = PhysicalInputAuthority()
        entered = threading.Barrier(3)
        release = threading.Event()
        errors = []
        error_guard = threading.Lock()

        def run(index):
            try:
                session = authority.acquire(
                    acquire_request(
                        key=f"desktop:test-{index}",
                        owner=f"owner_{index}",
                        deadline=time.monotonic_ns() + 2_000_000_000,
                    )
                )
                try:
                    entered.wait()
                    release.wait(1)
                finally:
                    session.release()
            except BaseException as exc:
                with error_guard:
                    errors.append(exc)

        threads = [threading.Thread(target=run, args=(index,)) for index in range(2)]
        for thread in threads:
            thread.start()
        entered.wait(timeout=1)
        release.set()
        for thread in threads:
            thread.join(2)
        self.assertEqual(errors, [])
        self.assertTrue(all(not thread.is_alive() for thread in threads))

    def test_session_is_noncopyable_and_foreign_validation_fails(self):
        authority = PhysicalInputAuthority()
        session = authority.acquire(acquire_request())
        with self.assertRaises(TypeError):
            copy.copy(session)
        with self.assertRaises(TypeError):
            copy.deepcopy(session)
        with self.assertRaises(PhysicalInputTokenError):
            PhysicalInputAuthority().validate(session)
        session.release()
        with self.assertRaises(PhysicalInputTokenError):
            session.release()

    def test_expired_and_cancelled_waiters_never_acquire(self):
        clock = MutableClock()
        authority = PhysicalInputAuthority(clock=clock)
        active = authority.acquire(acquire_request(deadline=2_000_000_000))
        cancelled = CancellationState()
        outcomes = []

        def wait_cancelled():
            try:
                authority.acquire(
                    acquire_request(owner="owner_waiter", deadline=3_000_000_000),
                    cancellation=cancelled,
                )
            except Exception as exc:
                outcomes.append(type(exc))

        thread = threading.Thread(target=wait_cancelled)
        thread.start()
        time.sleep(0.03)
        cancelled.cancel()
        thread.join(1)
        self.assertEqual(outcomes, [PhysicalInputCancelled])
        active.release()
        clock.advance(2_000_000_000)
        with self.assertRaises(PhysicalInputDeadlineExceeded):
            authority.acquire(
                acquire_request(owner="owner_expired", deadline=2_000_000_000)
            )

    def test_cleanup_order_is_buttons_nonmodifiers_then_reverse_modifiers(self):
        authority = PhysicalInputAuthority()
        session = authority.acquire(acquire_request())
        order = []
        session.record_button_down(
            MouseButton.LEFT,
            backend="synthetic",
            release=lambda: order.append("button") or True,
        )
        session.record_key_down(
            "ctrl",
            backend="synthetic",
            release=lambda: order.append("ctrl") or True,
        )
        session.record_key_down(
            "a",
            backend="synthetic",
            release=lambda: order.append("a") or True,
        )
        session.record_key_down(
            "shift",
            backend="synthetic",
            release=lambda: order.append("shift") or True,
        )
        result = session.release()
        self.assertEqual(order, ["button", "a", "shift", "ctrl"])
        self.assertEqual(result.status, CleanupStatus.COMPLETED)

    def test_unknown_cleanup_blocks_acquisition_until_retry_confirms(self):
        authority = PhysicalInputAuthority()
        original_owner = "owner_original"
        session = authority.acquire(acquire_request(owner=original_owner))
        release_confirmed = {"value": False}

        def release():
            return True if release_confirmed["value"] else None

        session.record_key_down("a", backend="synthetic", release=release)
        result = session.release()
        self.assertEqual(result.status, CleanupStatus.UNKNOWN)
        self.assertTrue(authority.status()["cleanup_unknown"])
        self.assertEqual(authority.status()["tracked_owner_count"], 1)
        self.assertEqual(session._state.cleanup_owner_id, original_owner)
        self.assertEqual(session._state.held_keys[0].owner_id, original_owner)
        self.assertNotIn(original_owner, repr(authority.status()))
        with self.assertRaises(PhysicalInputUnavailable):
            authority.acquire(acquire_request(owner="owner_blocked"))
        release_confirmed["value"] = True
        retried = authority.retry_cleanup()
        self.assertEqual(retried[0].status, CleanupStatus.COMPLETED)
        self.assertEqual(authority.status()["tracked_owner_count"], 0)
        self.assertIsNone(session._state.cleanup_owner_id)
        followup = authority.acquire(acquire_request(owner="owner_recovered"))
        followup.release()

    def test_encoding_work_does_not_wait_for_an_unrelated_input_owner(self):
        authority = PhysicalInputAuthority()
        session = authority.acquire(acquire_request(owner="owner_input"))
        finished = threading.Event()
        result = []

        def encode_and_hash():
            encoded = base64.b64encode(b"synthetic-cache-payload")
            result.append(hashlib.sha256(encoded).hexdigest())
            finished.set()

        worker = threading.Thread(target=encode_and_hash)
        worker.start()
        self.assertTrue(finished.wait(0.5))
        self.assertEqual(len(result[0]), 64)
        self.assertTrue(authority.status()["locked"])
        session.release()
        worker.join(1)

    def test_cleanup_retries_preserve_cumulative_release_facts(self):
        authority = PhysicalInputAuthority()
        session = authority.acquire(acquire_request())
        key_confirmed = False

        def release_key():
            return True if key_confirmed else None

        session.record_button_down(
            MouseButton.LEFT,
            backend="synthetic",
            release=lambda: True,
        )
        session.record_key_down(
            "a",
            backend="synthetic",
            release=release_key,
        )
        first = session.release()
        self.assertEqual(first.status, CleanupStatus.PARTIAL)
        self.assertEqual(first.released_buttons, [MouseButton.LEFT])
        self.assertEqual(first.released_keys, [])

        key_confirmed = True
        final = authority.retry_cleanup()[0]
        self.assertEqual(final.status, CleanupStatus.COMPLETED)
        self.assertEqual(final.released_buttons, [MouseButton.LEFT])
        self.assertEqual(final.released_keys, ["a"])

    def test_shutdown_cancels_at_checkpoint_and_waits_for_cleanup(self):
        authority = PhysicalInputAuthority()
        acquired = threading.Event()
        stopped = []

        def run():
            session = authority.acquire(
                acquire_request(deadline=time.monotonic_ns() + 2_000_000_000)
            )
            acquired.set()
            try:
                while True:
                    session.checkpoint()
                    time.sleep(0.005)
            except PhysicalInputCancelled:
                stopped.append(True)
            finally:
                session.release()

        thread = threading.Thread(target=run)
        thread.start()
        self.assertTrue(acquired.wait(1))
        authority.shutdown(time.monotonic_ns() + 1_000_000_000)
        thread.join(1)
        self.assertEqual(stopped, [True])
        self.assertFalse(authority.status()["locked"])
        self.assertTrue(authority.status()["shutting_down"])

    def test_maximum_held_age_cancels_owner_and_starts_cleanup(self):
        clock = MutableClock()
        authority = PhysicalInputAuthority(clock=clock)
        session = authority.acquire(
            acquire_request(deadline=1_100_000_000)
        )
        released = []
        session.record_key_down(
            "ctrl",
            backend="synthetic",
            release=lambda: released.append("ctrl") or True,
        )

        clock.advance(100_000_000)
        results = authority.retry_cleanup()

        self.assertEqual(released, ["ctrl"])
        self.assertEqual(results[0].status, CleanupStatus.UNKNOWN)
        self.assertEqual(
            results[0].error_category,
            "owner_did_not_quiesce",
        )
        self.assertTrue(authority.status()["expired_owner_present"])
        self.assertFalse(authority.status()["ready"])
        with self.assertRaises(PhysicalInputCancelled):
            session.checkpoint()
        final = session.release()
        self.assertEqual(final.status, CleanupStatus.COMPLETED)
        self.assertFalse(authority.status()["expired_owner_present"])

    def test_cleanup_callback_never_runs_under_the_state_condition(self):
        authority = PhysicalInputAuthority()
        session = authority.acquire(acquire_request())
        observed = []

        def release():
            observed.append(authority.status()["held_key_count"])
            return True

        session.record_key_down(
            "ctrl",
            backend="synthetic",
            release=release,
        )
        result = session.release()
        self.assertEqual(result.status, CleanupStatus.COMPLETED)
        self.assertEqual(observed, [1])

    def test_release_deadline_bounds_a_blocked_cleanup_callback(self):
        authority = PhysicalInputAuthority()
        session = authority.acquire(acquire_request())
        release_gate = threading.Event()
        session.record_key_down(
            "ctrl",
            backend="synthetic",
            release=lambda: release_gate.wait(1) or True,
        )

        started = time.monotonic()
        result = session.release(
            time.monotonic_ns() + 10_000_000,
        )
        elapsed = time.monotonic() - started

        self.assertLess(elapsed, 0.2)
        self.assertEqual(result.status, CleanupStatus.UNKNOWN)
        self.assertTrue(authority.status()["cleanup_unknown"])
        release_gate.set()
        deadline = time.monotonic() + 1
        while authority.status()["cleanup_unknown"] and time.monotonic() < deadline:
            time.sleep(0.005)
        self.assertFalse(authority.status()["cleanup_unknown"])
        recovered = authority.acquire(
            acquire_request(owner="owner_recovered")
        )
        recovered.release()

    def test_shutdown_deadline_is_not_extended_by_blocked_release(self):
        authority = PhysicalInputAuthority()
        session = authority.acquire(acquire_request())
        release_gate = threading.Event()
        session.record_button_down(
            MouseButton.LEFT,
            backend="synthetic",
            release=lambda: release_gate.wait(1) or True,
        )

        started = time.monotonic()
        results = authority.shutdown(
            time.monotonic_ns() + 10_000_000
        )
        elapsed = time.monotonic() - started

        self.assertLess(elapsed, 0.2)
        self.assertEqual(results[0].status, CleanupStatus.UNKNOWN)
        self.assertEqual(
            results[0].error_category,
            "owner_did_not_quiesce",
        )
        release_gate.set()
        session.release()

    def test_cleanup_waits_for_pending_native_down_before_releasing(self):
        clock = MutableClock()
        authority = PhysicalInputAuthority(clock=clock)
        session = authority.acquire(acquire_request(deadline=1_100_000_000))
        down_started = threading.Event()
        allow_down_return = threading.Event()
        completed_events = []

        class BlockingBackend(FakeBackend):
            def button_down(self, button):
                del button
                down_started.set()
                allow_down_return.wait(1)
                completed_events.append("down")
                return input_controller._SubmissionState.SUBMITTED

            def button_up(self, button):
                del button
                completed_events.append("up")
                return input_controller._SubmissionState.SUBMITTED

        backend = BlockingBackend()
        backend_selector = mock.patch.object(
            input_controller,
            "_select_backend",
            return_value=backend,
        )
        backend_selector.start()
        self.addCleanup(backend_selector.stop)
        failures = []
        cleanups = []

        def run():
            try:
                input_controller.execute_click(session, x=1, y=2)
            except PhysicalInputCancelled as exc:
                failures.append(type(exc))
            finally:
                cleanups.append(session.release())

        thread = threading.Thread(target=run)
        thread.start()
        self.assertTrue(down_started.wait(1))
        clock.advance(100_000_000)

        expired = authority.retry_cleanup()

        self.assertEqual(completed_events, [])
        self.assertEqual(expired[0].status, CleanupStatus.UNKNOWN)
        self.assertEqual(
            expired[0].error_category,
            "native_call_in_flight",
        )
        self.assertFalse(authority.status()["ready"])

        allow_down_return.set()
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(completed_events, ["down", "up"])
        self.assertEqual(failures, [PhysicalInputCancelled])
        self.assertEqual(cleanups[0].status, CleanupStatus.COMPLETED)
        self.assertEqual(authority.status()["held_button_count"], 0)
        self.assertTrue(authority.status()["ready"])

    def test_native_dispatch_completion_recovers_after_concurrent_release(self):
        authority = PhysicalInputAuthority()
        session = authority.acquire(acquire_request())
        dispatch_started = threading.Event()
        allow_dispatch_completion = threading.Event()
        failures = []

        def dispatch():
            try:
                with session.native_dispatch():
                    dispatch_started.set()
                    allow_dispatch_completion.wait(1)
            except Exception as exc:
                failures.append(exc)

        thread = threading.Thread(target=dispatch)
        thread.start()
        self.assertTrue(dispatch_started.wait(1))

        release = session.release(time.monotonic_ns() + 10_000_000)

        self.assertEqual(release.status, CleanupStatus.UNKNOWN)
        self.assertEqual(release.error_category, "native_call_in_flight")
        self.assertEqual(authority.status()["native_dispatch_in_flight"], 1)
        self.assertFalse(authority.status()["ready"])

        allow_dispatch_completion.set()
        thread.join(1)

        self.assertFalse(thread.is_alive())
        self.assertEqual(failures, [])
        self.assertEqual(authority.status()["native_dispatch_in_flight"], 0)
        self.assertFalse(authority.status()["cleanup_unknown"])
        self.assertTrue(authority.status()["ready"])

        recovered = authority.acquire(
            acquire_request(owner="owner_recovered")
        )
        recovered.release()

    def test_blocked_cleanup_callback_prevents_later_release_overlap(self):
        authority = PhysicalInputAuthority()
        session = authority.acquire(acquire_request())
        first_started = threading.Event()
        allow_first = threading.Event()
        later_started = threading.Event()
        order = []
        active = 0
        maximum_active = 0
        guard = threading.Lock()

        def first_release():
            nonlocal active, maximum_active
            with guard:
                active += 1
                maximum_active = max(maximum_active, active)
            order.append("button")
            first_started.set()
            allow_first.wait(1)
            with guard:
                active -= 1
            return True

        def later_release():
            nonlocal active, maximum_active
            with guard:
                active += 1
                maximum_active = max(maximum_active, active)
            order.append("key")
            later_started.set()
            with guard:
                active -= 1
            return True

        session.record_button_down(
            MouseButton.LEFT,
            backend="synthetic",
            release=first_release,
        )
        session.record_key_down(
            "a",
            backend="synthetic",
            release=later_release,
        )

        result = session.release(time.monotonic_ns() + 10_000_000)
        self.assertTrue(first_started.wait(1))
        self.assertFalse(later_started.is_set())
        self.assertEqual(result.status, CleanupStatus.UNKNOWN)
        self.assertEqual(result.error_category, "release_in_flight")

        allow_first.set()
        self.assertTrue(later_started.wait(1))
        deadline = time.monotonic() + 1
        while not authority.status()["ready"] and time.monotonic() < deadline:
            time.sleep(0.005)
        self.assertEqual(order, ["button", "key"])
        self.assertEqual(maximum_active, 1)
        self.assertTrue(authority.status()["ready"])

    def test_scheduled_cleanup_is_reported_as_release_in_flight(self):
        authority = PhysicalInputAuthority()
        session = authority.acquire(acquire_request())
        coordinator_started = threading.Event()
        allow_coordinator = threading.Event()
        callback_finished = threading.Event()
        run_cleanup = authority._run_cleanup_coordinator

        def delayed_cleanup(state, ordered_items):
            coordinator_started.set()
            allow_coordinator.wait(1)
            run_cleanup(state, ordered_items)

        def release_button():
            callback_finished.set()
            return True

        session.record_button_down(
            MouseButton.LEFT,
            backend="synthetic",
            release=release_button,
        )

        with mock.patch.object(
            authority,
            "_run_cleanup_coordinator",
            side_effect=delayed_cleanup,
        ):
            result = session.release(time.monotonic_ns() + 10_000_000)
            self.assertTrue(coordinator_started.wait(1))
            self.assertEqual(result.status, CleanupStatus.UNKNOWN)
            self.assertEqual(result.error_category, "release_in_flight")
            allow_coordinator.set()
            self.assertTrue(callback_finished.wait(1))

        deadline = time.monotonic() + 1
        while not authority.status()["ready"] and time.monotonic() < deadline:
            time.sleep(0.005)
        self.assertTrue(authority.status()["ready"])


class InputSequenceTests(unittest.TestCase):
    def setUp(self):
        self.original_factories = input_controller._BACKEND_FACTORIES
        self.original_cache = input_controller._BACKEND_CACHE
        self.platform_patcher = mock.patch.object(
            input_controller.platform,
            "system",
            return_value="Linux",
        )
        self.platform_patcher.start()
        self._set_unavailable_factories()

    def tearDown(self):
        self.platform_patcher.stop()
        input_controller._BACKEND_FACTORIES = self.original_factories
        input_controller._BACKEND_CACHE = self.original_cache

    @staticmethod
    def _unavailable():
        raise RuntimeError("synthetic backend unavailable")

    def _set_unavailable_factories(self):
        input_controller._BACKEND_FACTORIES = {
            name: self._unavailable
            for name in ("ydotool_wtype", "pyautogui", "sendinput", "xlib_xtest", "quartz")
        }
        input_controller._BACKEND_CACHE = {}

    def set_platform(self, platform_name):
        self.platform_patcher.stop()
        self.platform_patcher = mock.patch.object(
            input_controller.platform,
            "system",
            return_value=platform_name,
        )
        self.platform_patcher.start()

    def session(self, authority=None):
        authority = authority or PhysicalInputAuthority()
        return authority, authority.acquire(
            acquire_request(deadline=time.monotonic_ns() + 5_000_000_000)
        )

    def use_backend(self, backend, *, name=None):
        backend_name = name or backend.name
        input_controller._BACKEND_FACTORIES[backend_name] = lambda: backend
        input_controller._BACKEND_CACHE.pop(backend_name, None)

    def test_click_is_move_down_up(self):
        backend = FakeBackend()
        self.use_backend(backend)
        _, session = self.session()
        result = input_controller.execute_click(session, x=10, y=20)
        cleanup = session.release()
        self.assertEqual(
            backend.events,
            [("move", 10, 20), ("mouse_down", "left"), ("mouse_up", "left")],
        )
        self.assertEqual(result.backend_name, "pyautogui")
        self.assertEqual(result.emitted_event_count, 3)
        self.assertFalse(result.enhanced_mode)
        self.assertEqual(cleanup.status, CleanupStatus.NOT_NEEDED)

    def test_pointer_movement_is_unknown_without_initial_readback(self):
        class MissingInitialPointerBackend(FakeBackend):
            def __init__(self):
                super().__init__()
                self.position_reads = 0

            def pointer_position(self):
                self.position_reads += 1
                if self.position_reads == 1:
                    raise RuntimeError("synthetic initial pointer unavailable")
                return 10, 20

        backend = MissingInitialPointerBackend()
        self.use_backend(backend)
        _, session = self.session()
        trace = input_controller.InputExecutionTrace()

        input_controller.execute_move(session, x=10, y=20, trace=trace)

        self.assertEqual(trace.final_cursor_position, (10, 20))
        self.assertIsNone(trace.system_pointer_moved)
        session.release()

    def test_over_limit_sequences_execute_with_bounded_event_evidence(self):
        operations = {
            "click": lambda session, trace: input_controller.execute_click(
                session,
                x=1,
                y=2,
                count=2,
                trace=trace,
            ),
            "drag": lambda session, trace: input_controller.execute_drag(
                session,
                start_x=0,
                start_y=0,
                end_x=2,
                end_y=2,
                duration_seconds=0,
                steps=2,
                trace=trace,
            ),
            "key_press": lambda session, trace: input_controller.execute_key_press(
                session,
                key="a",
                presses=3,
                trace=trace,
            ),
            "hotkey": lambda session, trace: input_controller.execute_hotkey(
                session,
                keys=["ctrl", "shift", "a"],
                trace=trace,
            ),
            "type_text": lambda session, trace: input_controller.execute_type_text(
                session,
                text="AA",
                trace=trace,
            ),
        }
        with mock.patch.object(
            input_controller,
            "ADAPTER_DISPATCH_EVENTS_MAX",
            4,
        ):
            for name, operation in operations.items():
                with self.subTest(operation=name):
                    backend = FakeBackend()
                    self.use_backend(backend)
                    _, session = self.session()
                    trace = input_controller.InputExecutionTrace()

                    operation(session, trace)

                    cleanup = session.release()
                    self.assertTrue(backend.events)
                    self.assertTrue(trace.call_started)
                    self.assertTrue(trace.call_returned)
                    self.assertIs(trace.provider_accepted, True)
                    self.assertGreater(trace.emitted_event_count, 4)
                    self.assertTrue(trace.emitted_events_truncated)
                    self.assertEqual(len(trace.emitted_events), 4)
                    self.assertEqual(
                        [event.ordinal for event in trace.emitted_events[:-1]],
                        [0, 1, 2],
                    )
                    self.assertEqual(
                        trace.emitted_events[-1].ordinal,
                        trace.emitted_event_count - 1,
                    )
                    self.assertEqual(cleanup.status, CleanupStatus.NOT_NEEDED)

    def test_unicode_attempt_count_includes_each_utf16_native_event(self):
        backend = FakeBackend()
        backend.supports_unicode_text = True
        self.use_backend(backend)
        _, session = self.session()
        trace = input_controller.InputExecutionTrace()

        with mock.patch.object(
            input_controller,
            "ADAPTER_DISPATCH_EVENTS_MAX",
            3,
        ):
            input_controller.execute_type_text(
                session,
                text="\U0001f600",
                trace=trace,
            )

        cleanup = session.release()
        self.assertEqual(len(backend.events), 4)
        self.assertTrue(trace.call_started)
        self.assertTrue(trace.call_returned)
        self.assertEqual(trace.emitted_event_count, 4)
        self.assertTrue(trace.emitted_events_truncated)
        self.assertEqual(
            [event.ordinal for event in trace.emitted_events],
            [0, 1, 3],
        )
        self.assertEqual(cleanup.status, CleanupStatus.NOT_NEEDED)

    def test_named_operation_pairs_do_not_interleave(self):
        operations = {
            "click": lambda session: input_controller.execute_click(
                session, x=1, y=2
            ),
            "drag": lambda session: input_controller.execute_drag(
                session,
                start_x=0,
                start_y=0,
                end_x=3,
                end_y=4,
                duration_seconds=0,
                steps=2,
            ),
            "hotkey": lambda session: input_controller.execute_hotkey(
                session, keys=["ctrl", "a"]
            ),
            "typing": lambda session: input_controller.execute_type_text(
                session, text="a"
            ),
            "scroll": lambda session: input_controller.execute_scroll(
                session,
                x=1,
                y=2,
                delta_x=0,
                delta_y=1,
            ),
        }
        pairs = (
            ("click", "click"),
            ("click", "drag"),
            ("drag", "hotkey"),
            ("typing", "scroll"),
        )

        for pair in pairs:
            with self.subTest(pair=pair):
                backend = FakeBackend()
                self.use_backend(backend)
                authority = PhysicalInputAuthority()
                barrier = threading.Barrier(3)
                sequence_log = []
                guard = threading.Lock()

                def run(index, operation_name):
                    barrier.wait()
                    session = authority.acquire(
                        acquire_request(
                            owner=f"owner_{index}",
                            deadline=time.monotonic_ns()
                            + 2_000_000_000,
                        )
                    )
                    try:
                        with guard:
                            sequence_log.append(
                                (operation_name, index, "start")
                            )
                        operations[operation_name](session)
                        with guard:
                            sequence_log.append(
                                (operation_name, index, "end")
                            )
                    finally:
                        session.release()

                threads = [
                    threading.Thread(
                        target=run,
                        args=(index, operation_name),
                    )
                    for index, operation_name in enumerate(pair)
                ]
                for thread in threads:
                    thread.start()
                barrier.wait()
                for thread in threads:
                    thread.join(2)
                self.assertTrue(
                    all(not thread.is_alive() for thread in threads)
                )
                self.assertEqual(len(sequence_log), 4)
                self.assertEqual(
                    sequence_log[0][1],
                    sequence_log[1][1],
                )
                self.assertEqual(sequence_log[0][2], "start")
                self.assertEqual(sequence_log[1][2], "end")
                self.assertEqual(
                    sequence_log[2][1],
                    sequence_log[3][1],
                )
                self.assertEqual(sequence_log[2][2], "start")
                self.assertEqual(sequence_log[3][2], "end")

    def test_drag_fault_after_down_runs_button_cleanup_without_replay(self):
        backend = FakeBackend(fail=("move", 2))
        self.use_backend(backend)
        _, session = self.session()
        with self.assertRaises(RuntimeError):
            input_controller.execute_drag(
                session,
                start_x=0,
                start_y=0,
                end_x=10,
                end_y=10,
                duration_seconds=0,
                steps=2,
            )
        cleanup = session.release()
        self.assertEqual(
            backend.events,
            [
                ("move", 0, 0),
                ("mouse_down", "left"),
                ("move", 5, 5),
                ("mouse_up", "left"),
            ],
        )
        self.assertEqual(cleanup.status, CleanupStatus.COMPLETED)

    def test_hotkey_fault_releases_nonmodifier_then_modifier(self):
        backend = FakeBackend(fail=("key_down", 2))
        self.use_backend(backend)
        _, session = self.session()
        with self.assertRaises(RuntimeError):
            input_controller.execute_hotkey(session, keys=["ctrl", "x"])
        cleanup = session.release()
        self.assertEqual(
            backend.events,
            [
                ("key_down", "ctrl"),
                ("key_down", "x"),
                ("key_up", "x"),
                ("key_up", "ctrl"),
            ],
        )
        self.assertEqual(cleanup.status, CleanupStatus.COMPLETED)

    def test_uppercase_fault_releases_character_then_shift_and_redacts_cleanup(self):
        backend = FakeBackend(fail=("key_down", 2))
        self.use_backend(backend)
        _, session = self.session()
        with self.assertRaises(RuntimeError):
            input_controller.execute_type_text(session, text="Q")
        cleanup = session.release()
        self.assertEqual(
            backend.events,
            [
                ("key_down", "shift"),
                ("key_down", "q"),
                ("key_up", "q"),
                ("key_up", "shift"),
            ],
        )
        self.assertEqual(cleanup.released_keys, ["text_key", "text_modifier"])
        self.assertNotIn("q", repr(cleanup).lower())

    def test_fallback_typing_translates_shifted_punctuation_and_controls(self):
        backend = FakeBackend()
        self.use_backend(backend)
        _, session = self.session()
        input_controller.execute_type_text(session, text="!:\n\t")
        session.release()
        self.assertEqual(
            backend.events,
            [
                ("key_down", "shift"),
                ("key_down", "1"),
                ("key_up", "1"),
                ("key_up", "shift"),
                ("key_down", "shift"),
                ("key_down", ";"),
                ("key_up", ";"),
                ("key_up", "shift"),
                ("key_down", "enter"),
                ("key_up", "enter"),
                ("key_down", "tab"),
                ("key_up", "tab"),
            ],
        )

    def test_unicode_typing_keeps_punctuation_on_unicode_path(self):
        backend = FakeBackend()
        backend.supports_unicode_text = True
        self.use_backend(backend)
        _, session = self.session()
        input_controller.execute_type_text(session, text="!")
        session.release()
        self.assertEqual(
            backend.events,
            [("text_down", ord("!")), ("text_up", ord("!"))],
        )

    def test_typed_content_and_owner_identity_never_enter_input_logs(self):
        backend = FakeBackend(fail=("key_down", 2))
        self.use_backend(backend)
        _, session = self.session()
        messages = []

        class Capture(logging.Handler):
            def emit(self, record):
                messages.append(self.format(record))

        handler = Capture()
        input_controller.logger.addHandler(handler)
        try:
            with self.assertRaises(RuntimeError):
                input_controller.execute_type_text(
                    session,
                    text="SensitiveSyntheticText",
                )
            session.release()
        finally:
            input_controller.logger.removeHandler(handler)
        captured = "\n".join(messages)
        self.assertNotIn("SensitiveSyntheticText", captured)
        self.assertNotIn(session.owner_id, captured)

    def test_cancellation_is_checked_before_each_event(self):
        backend = FakeBackend()
        self.use_backend(backend)
        authority = PhysicalInputAuthority()
        cancellation = CancellationState()
        session = authority.acquire(
            acquire_request(deadline=time.monotonic_ns() + 1_000_000_000),
            cancellation=cancellation,
        )
        cancellation.cancel()
        with self.assertRaises(PhysicalInputCancelled):
            input_controller.execute_click(session, x=1, y=2)
        session.release()
        self.assertEqual(backend.events, [])

    def test_backend_readiness_requires_loaded_backend_and_desktop_identity(self):
        backend = FakeBackend()
        self.use_backend(backend)
        with mock.patch.object(
            input_controller,
            "resolve_desktop_resource_key",
            return_value=None,
        ):
            status = input_controller.get_input_backend_status()
        self.assertFalse(status["mouse_available"])

        with mock.patch.object(
            input_controller,
            "resolve_desktop_resource_key",
            return_value="desktop:test",
        ):
            status = input_controller.get_input_backend_status()
        self.assertTrue(status["mouse_available"])
        self.assertTrue(status["keyboard_available"])

    def test_backend_readiness_requires_operation_level_support(self):
        class PartialBackend(FakeBackend):
            def supports(self, operation, *, keys=(), text=None):
                del keys, text
                return operation != "hold_key"

        self.use_backend(PartialBackend())
        with mock.patch.object(
            input_controller,
            "resolve_desktop_resource_key",
            return_value="desktop:test",
        ):
            status = input_controller.get_input_backend_status()
        self.assertFalse(status["keyboard_available"])

    def test_operation_matrix_matches_existing_native_coverage(self):
        expected = {
            "Windows": {
                "move": ("pyautogui",),
                "scroll": ("pyautogui",),
                "click": ("sendinput", "pyautogui"),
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
                "drag": ("quartz", "pyautogui"),
                "key_press": ("pyautogui",),
                "hotkey": ("pyautogui",),
                "hold_key": ("pyautogui",),
                "type": ("pyautogui",),
            },
        }
        for platform_name, operations in expected.items():
            self.set_platform(platform_name)
            for operation, order in operations.items():
                with self.subTest(platform=platform_name, operation=operation):
                    self.assertEqual(input_controller._operation_order(operation), order)

    def test_hold_key_pairs_down_wait_and_up(self):
        backend = FakeBackend()
        self.use_backend(backend)
        _, session = self.session()

        result = input_controller.execute_hold_key(
            session,
            key="shift",
            duration_seconds=0,
        )
        cleanup = session.release()

        self.assertEqual(
            backend.events,
            [("key_down", "shift"), ("key_up", "shift")],
        )
        self.assertEqual(result.emitted_event_count, 2)
        self.assertEqual(cleanup.status, CleanupStatus.NOT_NEEDED)

    def test_probe_failure_selects_fallback_before_dispatch(self):
        self.set_platform("Windows")
        primary = FakeBackend(name="sendinput", ready=False)
        fallback = FakeBackend()
        self.use_backend(primary)
        self.use_backend(fallback)
        _, session = self.session()

        result = input_controller.execute_click(session, x=4, y=8)
        session.release()

        self.assertEqual(primary.events, [])
        self.assertEqual(
            fallback.events,
            [("move", 4, 8), ("mouse_down", "left"), ("mouse_up", "left")],
        )
        self.assertEqual(result.backend_name, "pyautogui")

    def test_no_fallback_after_native_dispatch_begins(self):
        self.set_platform("Windows")
        primary = FakeBackend(name="sendinput", fail=("move", 1))
        fallback = FakeBackend()
        self.use_backend(primary)
        self.use_backend(fallback)
        _, session = self.session()

        with self.assertRaises(input_controller._InputSubmissionError) as raised:
            input_controller.execute_click(session, x=4, y=8)
        session.release()

        self.assertEqual(raised.exception.state, input_controller._SubmissionState.UNKNOWN)
        self.assertEqual(primary.events, [("move", 4, 8)])
        self.assertEqual(fallback.events, [])

    def test_definitely_rejected_down_discards_reservation(self):
        backend = FakeBackend(
            result={
                ("mouse_down", 1): input_controller._SubmissionState.NOT_SUBMITTED,
            }
        )
        self.use_backend(backend)
        authority, session = self.session()

        with self.assertRaises(input_controller._InputSubmissionError) as raised:
            input_controller.execute_click(session, x=1, y=2)
        cleanup = session.release()

        self.assertEqual(
            raised.exception.state,
            input_controller._SubmissionState.NOT_SUBMITTED,
        )
        self.assertEqual(cleanup.status, CleanupStatus.NOT_NEEDED)
        self.assertEqual(authority.status()["held_button_count"], 0)
        self.assertEqual(
            backend.events,
            [("move", 1, 2), ("mouse_down", "left")],
        )

    def test_unknown_down_remains_owned_until_same_backend_cleanup(self):
        backend = FakeBackend(fail=("mouse_down", 1))
        self.use_backend(backend)
        authority, session = self.session()

        with self.assertRaises(input_controller._InputSubmissionError):
            input_controller.execute_click(session, x=1, y=2)
        self.assertEqual(authority.status()["held_button_count"], 1)
        cleanup = session.release()

        self.assertEqual(cleanup.status, CleanupStatus.COMPLETED)
        self.assertEqual(
            backend.events,
            [
                ("move", 1, 2),
                ("mouse_down", "left"),
                ("mouse_up", "left"),
            ],
        )

    def test_unknown_up_keeps_cleanup_unresolved(self):
        backend = FakeBackend(
            result={
                ("key_up", 1): input_controller._SubmissionState.UNKNOWN,
                ("key_up", 2): input_controller._SubmissionState.UNKNOWN,
            }
        )
        self.use_backend(backend)
        authority, session = self.session()

        with self.assertRaises(input_controller._InputSubmissionError):
            input_controller.execute_key_press(session, key="a")
        cleanup = session.release()

        self.assertEqual(cleanup.status, CleanupStatus.UNKNOWN)
        self.assertEqual(authority.status()["held_key_count"], 1)
        self.assertTrue(authority.status()["cleanup_unknown"])

    def test_controller_does_not_mutate_desktop_or_pyautogui_globals(self):
        source = (
            COMPUTER_INTERACTION_ROOT / "services" / "input_controller.py"
        ).read_text(encoding="utf-8")
        for forbidden in (
            ".Xauthority",
            "os.environ[",
            ".PAUSE =",
            ".FAILSAFE =",
            ".TYPEWRITE_PAUSE =",
        ):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, source)


class NativeBackendTests(unittest.TestCase):
    class WindowsApi:
        def __init__(self, *, left=0, top=0, width=1920, height=1080):
            self.metrics = {
                input_controller._SM_XVIRTUALSCREEN: left,
                input_controller._SM_YVIRTUALSCREEN: top,
                input_controller._SM_CXVIRTUALSCREEN: width,
                input_controller._SM_CYVIRTUALSCREEN: height,
            }

        def GetSystemMetrics(self, index):
            return self.metrics[index]

        def MapVirtualKeyW(self, virtual_key, _mode):
            return virtual_key

    def test_controller_imports_as_windows_without_optional_wrapper_modules(self):
        with mock.patch("platform.system", return_value="Windows"):
            module = load_input_controller()
        self.assertTrue(hasattr(module, "_WindowsSendInputBackend"))

    def test_sendinput_validates_accepted_record_count(self):
        accepted = []

        def send_input(_count, record, _size):
            accepted.append(record._obj.type)
            return 1

        backend = input_controller._WindowsSendInputBackend(
            user32=self.WindowsApi(),
            send_input=send_input,
        )
        self.assertTrue(backend.supports("hold_key", keys=("shift",)))
        self.assertFalse(backend.supports("hold_key", keys=("not-a-key",)))
        self.assertEqual(
            backend.move(10, 20),
            input_controller._SubmissionState.SUBMITTED,
        )
        self.assertEqual(
            backend.button_down(MouseButton.LEFT),
            input_controller._SubmissionState.SUBMITTED,
        )
        self.assertEqual(
            backend.key_down("ctrl"),
            input_controller._SubmissionState.SUBMITTED,
        )
        self.assertEqual(
            backend.text_down(ord("A")),
            input_controller._SubmissionState.SUBMITTED,
        )
        self.assertEqual(
            backend.text_up(ord("A")),
            input_controller._SubmissionState.SUBMITTED,
        )
        self.assertEqual(accepted, [0, 0, 1, 1, 1])

    def test_sendinput_emits_generic_ctrl_and_alt_as_left_keys(self):
        submitted = []
        user32 = self.WindowsApi()
        scan_codes = {
            input_controller._WINDOWS_VK_CODES["ctrl"]: 0x1D,
            input_controller._WINDOWS_VK_CODES["alt"]: 0x38,
            input_controller._WINDOWS_VK_CODES["delete"]: 0x53,
        }
        user32.MapVirtualKeyW = lambda virtual_key, _mode: scan_codes[virtual_key]

        def send_input(_count, record, _size):
            keyboard = record._obj.ki
            submitted.append(
                (keyboard.wVk, keyboard.wScan, keyboard.dwFlags)
            )
            return 1

        backend = input_controller._WindowsSendInputBackend(
            user32=user32,
            send_input=send_input,
        )

        modifier_cases = (("ctrl", 0x1D), ("control", 0x1D), ("alt", 0x38))
        for key, scan_code in modifier_cases:
            with self.subTest(key=key):
                first_record = len(submitted)
                self.assertEqual(
                    backend.key_down(key),
                    input_controller._SubmissionState.SUBMITTED,
                )
                self.assertEqual(
                    backend.key_up(key),
                    input_controller._SubmissionState.SUBMITTED,
                )
                self.assertEqual(
                    submitted[first_record:],
                    [
                        (0, scan_code, input_controller._KEYEVENTF_SCANCODE),
                        (
                            0,
                            scan_code,
                            input_controller._KEYEVENTF_SCANCODE
                            | input_controller._KEYEVENTF_KEYUP,
                        ),
                    ],
                )

        self.assertEqual(
            backend.key_down("delete"),
            input_controller._SubmissionState.SUBMITTED,
        )
        self.assertEqual(
            submitted[-1],
            (
                0,
                0x53,
                input_controller._KEYEVENTF_SCANCODE
                | input_controller._KEYEVENTF_EXTENDEDKEY,
            ),
        )

    def test_sendinput_maps_the_entire_virtual_desktop(self):
        submitted = []

        def send_input(_count, record, _size):
            mouse = record._obj.mi
            submitted.append((mouse.dx, mouse.dy, mouse.dwFlags))
            return 1

        backend = input_controller._WindowsSendInputBackend(
            user32=self.WindowsApi(
                left=-1920,
                top=-1080,
                width=3840,
                height=2160,
            ),
            send_input=send_input,
        )

        self.assertEqual(
            backend.move(-1920, -1080),
            input_controller._SubmissionState.SUBMITTED,
        )
        self.assertEqual(
            backend.move(1919, 1079),
            input_controller._SubmissionState.SUBMITTED,
        )
        self.assertEqual(
            backend.move(0, 0),
            input_controller._SubmissionState.SUBMITTED,
        )

        expected_flags = (
            input_controller._MOUSEEVENTF_MOVE
            | input_controller._MOUSEEVENTF_VIRTUALDESK
            | input_controller._MOUSEEVENTF_ABSOLUTE
        )
        self.assertEqual(submitted[0], (0, 0, expected_flags))
        self.assertEqual(submitted[1], (65_535, 65_535, expected_flags))
        self.assertEqual(
            submitted[2],
            (
                (1920 * 65_535 + 3839 // 2) // 3839,
                (1080 * 65_535 + 2159 // 2) // 2159,
                expected_flags,
            ),
        )

    def test_sendinput_rejects_coordinates_outside_the_virtual_desktop(self):
        submitted = []
        backend = input_controller._WindowsSendInputBackend(
            user32=self.WindowsApi(left=-100, top=-50, width=300, height=200),
            send_input=lambda *_args: submitted.append(True) or 1,
        )

        for point in ((-101, 0), (200, 0), (0, -51), (0, 150)):
            with self.subTest(point=point):
                self.assertEqual(
                    backend.move(*point),
                    input_controller._SubmissionState.NOT_SUBMITTED,
                )
        self.assertEqual(submitted, [])

        invalid_geometry = input_controller._WindowsSendInputBackend(
            user32=self.WindowsApi(width=0),
            send_input=lambda *_args: submitted.append(True) or 1,
        )
        self.assertEqual(
            invalid_geometry.move(0, 0),
            input_controller._SubmissionState.NOT_SUBMITTED,
        )
        self.assertEqual(submitted, [])

    def test_sendinput_only_backend_executes_paired_hold_and_reports_ready(self):
        accepted = []

        def send_input(_count, record, _size):
            accepted.append(record._obj.ki.dwFlags)
            return 1

        backend = input_controller._WindowsSendInputBackend(
            user32=self.WindowsApi(),
            send_input=send_input,
        )
        original_factories = input_controller._BACKEND_FACTORIES
        original_cache = input_controller._BACKEND_CACHE
        try:
            input_controller._BACKEND_FACTORIES = {
                name: (lambda: backend)
                if name == "sendinput"
                else (lambda: (_ for _ in ()).throw(RuntimeError("unavailable")))
                for name in ("ydotool_wtype", "pyautogui", "sendinput", "xlib_xtest", "quartz")
            }
            input_controller._BACKEND_CACHE = {}
            authority = PhysicalInputAuthority()
            session = authority.acquire(acquire_request())
            with (
                mock.patch.object(input_controller.platform, "system", return_value="Windows"),
                mock.patch.object(
                    input_controller,
                    "resolve_desktop_resource_key",
                    return_value="desktop:windows-test",
                ),
            ):
                status = input_controller.get_input_backend_status()
                result = input_controller.execute_hold_key(
                    session,
                    key="shift",
                    duration_seconds=0,
                )
            cleanup = session.release()
        finally:
            input_controller._BACKEND_FACTORIES = original_factories
            input_controller._BACKEND_CACHE = original_cache

        self.assertTrue(status["keyboard_available"])
        self.assertEqual(result.backend_name, "sendinput")
        self.assertEqual(result.emitted_event_count, 2)
        self.assertEqual(len(accepted), 2)
        self.assertNotEqual(accepted[0], accepted[1])
        self.assertEqual(cleanup.status, CleanupStatus.NOT_NEEDED)

    def test_sendinput_zero_is_definitively_not_submitted(self):
        backend = input_controller._WindowsSendInputBackend(
            user32=self.WindowsApi(),
            send_input=lambda _count, _record, _size: 0,
        )
        self.assertEqual(
            backend.button_down(MouseButton.LEFT),
            input_controller._SubmissionState.NOT_SUBMITTED,
        )

    def test_xtest_sync_failure_after_down_keeps_same_backend_for_cleanup(self):
        class X:
            MotionNotify = 1
            ButtonPress = 2
            ButtonRelease = 3

        class Display:
            def __init__(self):
                self.sync_count = 0

            def sync(self):
                self.sync_count += 1
                if self.sync_count == 3:
                    raise RuntimeError("synthetic sync fault")

        class XTest:
            def __init__(self):
                self.events = []

            def fake_input(self, _display, event_type, *args, **kwargs):
                self.events.append((event_type, args, kwargs))

        display = Display()
        xtest = XTest()
        backend = input_controller._LinuxXTestBackend(
            display=display,
            x_module=X,
            xtest_module=xtest,
        )
        authority = PhysicalInputAuthority()
        session = authority.acquire(
            acquire_request(deadline=time.monotonic_ns() + 5_000_000_000)
        )
        with (
            mock.patch.object(
                input_controller,
                "_select_backend",
                return_value=backend,
            ),
            self.assertRaises(input_controller._InputSubmissionError),
        ):
            input_controller.execute_drag(
                session,
                start_x=0,
                start_y=0,
                end_x=2,
                end_y=2,
                duration_seconds=0,
                steps=1,
            )

        self.assertEqual(authority.status()["held_button_count"], 1)
        cleanup = session.release()
        self.assertEqual(cleanup.status, CleanupStatus.COMPLETED)
        self.assertEqual(
            [event[0] for event in xtest.events],
            [X.MotionNotify, X.ButtonPress, X.MotionNotify, X.ButtonRelease],
        )

    def test_quartz_drag_failure_preserves_button_until_cleanup(self):
        class Quartz:
            kCGHIDEventTap = 1
            kCGMouseButtonLeft = 0
            kCGMouseButtonRight = 1
            kCGMouseButtonCenter = 2
            kCGEventMouseMoved = 10
            kCGEventLeftMouseDown = 11
            kCGEventLeftMouseDragged = 12
            kCGEventLeftMouseUp = 13
            kCGEventRightMouseDown = 14
            kCGEventRightMouseDragged = 15
            kCGEventRightMouseUp = 16
            kCGEventOtherMouseDown = 17
            kCGEventOtherMouseDragged = 18
            kCGEventOtherMouseUp = 19

            def __init__(self):
                self.posts = []

            @staticmethod
            def CGEventCreateMouseEvent(_source, event_type, point, button):
                return event_type, point, button

            def CGEventPost(self, _tap, event):
                self.posts.append(event)
                if len(self.posts) == 3:
                    raise RuntimeError("synthetic Quartz fault")

        quartz = Quartz()
        backend = input_controller._MacQuartzBackend(quartz=quartz)
        authority = PhysicalInputAuthority()
        session = authority.acquire(
            acquire_request(deadline=time.monotonic_ns() + 5_000_000_000)
        )
        with (
            mock.patch.object(
                input_controller,
                "_select_backend",
                return_value=backend,
            ),
            self.assertRaises(input_controller._InputSubmissionError),
        ):
            input_controller.execute_drag(
                session,
                start_x=0,
                start_y=0,
                end_x=2,
                end_y=2,
                duration_seconds=0,
                steps=1,
            )

        self.assertEqual(authority.status()["held_button_count"], 1)
        cleanup = session.release()
        self.assertEqual(cleanup.status, CleanupStatus.COMPLETED)
        self.assertEqual(len(quartz.posts), 4)


class NativeInputBypassTests(unittest.TestCase):
    def test_native_emission_calls_exist_only_in_input_controller(self):
        event_methods = {
            "CGEventPost",
            "SendInput",
            "click",
            "doubleClick",
            "dragTo",
            "fake_input",
            "hotkey",
            "hscroll",
            "keyDown",
            "keyUp",
            "keybd_event",
            "mouseDown",
            "mouseUp",
            "mouse_event",
            "moveTo",
            "press",
            "scroll",
            "typewrite",
            "write",
        }
        violations = []
        for path in COMPUTER_INTERACTION_ROOT.rglob("*.py"):
            if path.is_relative_to(COMPUTER_INTERACTION_ROOT / "legacy"):
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            call_aliases = {}
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    for alias in node.names:
                        if alias.name in event_methods:
                            call_aliases[alias.asname or alias.name] = alias.name
                elif (
                    isinstance(node, ast.Assign)
                    and isinstance(node.value, ast.Attribute)
                    and node.value.attr in event_methods
                ):
                    for target in node.targets:
                        if isinstance(target, ast.Name):
                            call_aliases[target.id] = node.value.attr
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                called_name = None
                if isinstance(node.func, ast.Attribute):
                    called_name = node.func.attr
                elif isinstance(node.func, ast.Name):
                    called_name = call_aliases.get(node.func.id, node.func.id)
                if called_name in event_methods and path.name != "input_controller.py":
                    violations.append(
                        (path.relative_to(COMPUTER_INTERACTION_ROOT), node.lineno)
                    )
        self.assertEqual(violations, [])

    def test_native_input_imports_and_ctypes_are_confined(self):
        native_modules = {
            "pyautogui",
            "Xlib",
            "Quartz",
            "quartz",
            "ApplicationServices",
            "AppKit",
            "comtypes",
        }
        ctypes_allowed = {
            Path("core/physical_input.py"),
            Path("core/runtime.py"),
            Path("platforms/windows/native.py"),
            Path("platforms/macos/native.py"),
            Path("platforms/windows/semantic.py"),
            Path("services/input_controller.py"),
        }
        xlib_allowed = {
            Path("services/input_controller.py"),
            Path("platforms/linux/x11.py"),
        }
        observation_native_allowed = {Path("platforms/macos/native.py")}
        macos_semantic_provider = Path("platforms/macos/semantic.py")
        windows_semantic_provider = Path("platforms/windows/semantic.py")
        appkit_allowed = {
            macos_semantic_provider,
            Path("scripts/qualify_macos_visual_adapter.py"),
        }
        violations = []
        for path in COMPUTER_INTERACTION_ROOT.rglob("*.py"):
            if path.is_relative_to(COMPUTER_INTERACTION_ROOT / "legacy"):
                continue
            relative = path.relative_to(COMPUTER_INTERACTION_ROOT)
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                imported = []
                if isinstance(node, ast.Import):
                    imported = [alias.name.split(".", 1)[0] for alias in node.names]
                elif isinstance(node, ast.ImportFrom) and node.module:
                    imported = [node.module.split(".", 1)[0]]
                elif (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "import_module"
                    and node.args
                    and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)
                ):
                    imported = [node.args[0].value.split(".", 1)[0]]
                for module_name in imported:
                    if (
                        module_name in native_modules
                        and path.name != "input_controller.py"
                        and not (
                            module_name == "Xlib"
                            and relative in xlib_allowed
                        )
                        and relative not in observation_native_allowed
                        and not (
                            module_name == "ApplicationServices"
                            and relative == macos_semantic_provider
                        )
                        and not (
                            module_name == "AppKit"
                            and relative in appkit_allowed
                        )
                        and not (
                            module_name == "comtypes"
                            and relative == windows_semantic_provider
                        )
                    ):
                        violations.append((relative, node.lineno, module_name))
                    if module_name == "ctypes" and relative not in ctypes_allowed:
                        violations.append((relative, node.lineno, module_name))
        self.assertEqual(violations, [])

    def test_non_input_modules_do_not_depend_on_physical_input_authority(self):
        protected_terms = (
            "capture",
            "cache",
            "encoding",
            "serialization",
            "store",
        )
        forbidden_suffixes = (
            "core.physical_input",
            "services.input_controller",
        )
        violations = []
        for path in COMPUTER_INTERACTION_ROOT.rglob("*.py"):
            if path.is_relative_to(COMPUTER_INTERACTION_ROOT / "legacy"):
                continue
            relative = path.relative_to(COMPUTER_INTERACTION_ROOT)
            if not any(term in path.stem for term in protected_terms):
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    modules = {alias.name for alias in node.names}
                elif isinstance(node, ast.ImportFrom) and node.module:
                    modules = {node.module}
                else:
                    continue
                for module_name in modules:
                    if module_name.endswith(forbidden_suffixes):
                        violations.append((relative, node.lineno, module_name))
        self.assertEqual(violations, [])


if __name__ == "__main__":
    unittest.main()
