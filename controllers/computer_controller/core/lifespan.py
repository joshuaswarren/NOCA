"""Lifecycle coordination for cleanup retry and bounded shutdown."""

from __future__ import annotations

import asyncio
import logging
import platform
import secrets
import tempfile
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI

from computer_controller.contracts.adapters import AdapterPlatform
from computer_controller.contracts.config import get_runtime_config
from computer_controller.contracts.stores import RootLifecycle
from computer_controller.core.artifacts import BaseArtifactStore
from computer_controller.core.identities import identity_authority
from computer_controller.core.idempotency import BoundedIdempotencyStore
from computer_controller.core.physical_input import (
    physical_input_authority,
    resolve_desktop_resource_key,
)
from computer_controller.core.resource_lifecycle import RootSchedulerLifecycle
from computer_controller.core.resource_keys import clipboard_resource_key_for_desktop
from computer_controller.core.root_registry import BoundedRootRegistry, SystemClock
from computer_controller.core.reconciler import (
    SemanticWorkerSnapshot,
    StrictReconciler,
    VisualPlanningSnapshot,
)
from computer_controller.core.scheduler import BoundedResourceScheduler
from computer_controller.core.semantic import CachedSemanticReader, SemanticCursorCodec
from computer_controller.core.semantic_worker import (
    PipeSemanticWorkerClient,
    Slot0SemanticWorkerSupervisor,
)
from computer_controller.core.states import (
    SemanticStateStore,
    VisualStateStore,
    semantic_state_limits,
    visual_state_limits,
)
from computer_controller.services.root_discovery import RootDiscoveryService
from computer_controller.services.coordinator import (
    ActionCoordinator,
    VisualExecutionBinding,
)
from computer_controller.services.idempotency import (
    IdempotentMutationService,
    idempotency_owner_lost_response,
)
from computer_controller.services.http_artifacts import Phase1ArtifactService
from computer_controller.services.http_diagnostics import Phase1DiagnosticsService
from computer_controller.services.http_health import Phase1HealthService
from computer_controller.services.http_surface import Phase1HttpApplicationService
from computer_controller.services.input_controller import get_input_backend_status
from computer_controller.services.semantic import SemanticObservationService
from computer_controller.services.successors import BasicSuccessorService
from computer_controller.services.visual_capture import VisualCaptureService
from computer_controller.services.visual_preflight import VisualPreflightService


logger = logging.getLogger(__name__)
SHUTDOWN_TIMEOUT_NS = 5_000_000_000
CLEANUP_RETRY_SECONDS = 0.1
_COMMON_VISUAL_KEYS = frozenset(
    {
        *(chr(value) for value in range(ord("a"), ord("z") + 1)),
        *(str(value) for value in range(10)),
        "alt",
        "backspace",
        "command",
        "control",
        "delete",
        "down",
        "end",
        "enter",
        "escape",
        "home",
        "left",
        "meta",
        "pagedown",
        "pageup",
        "right",
        "shift",
        "space",
        "super",
        "tab",
        "up",
    }
)
_COMMON_VISUAL_KEY_ALIASES = {
    "cmd": "command",
    "ctrl": "control",
    "del": "delete",
    "esc": "escape",
    "return": "enter",
    "win": "super",
}
_WINDOWS_VISUAL_KEYS = frozenset(
    {
        *(_COMMON_VISUAL_KEYS - {"meta", "super"}),
        *(f"f{value}" for value in range(1, 13)),
        "capslock",
        "insert",
        "numlock",
    }
)
# Same set as Windows; the XTest backend can press all of these.
_LINUX_VISUAL_KEYS = frozenset(
    {
        *_COMMON_VISUAL_KEYS,
        *(f"f{value}" for value in range(1, 13)),
        "capslock",
        "insert",
        "numlock",
    }
)
_WINDOWS_VISUAL_KEY_ALIASES = {
    **_COMMON_VISUAL_KEY_ALIASES,
    "meta": "command",
    "super": "command",
    "win": "command",
}
_MACOS_VISUAL_KEYS = frozenset(
    {
        *(_COMMON_VISUAL_KEYS - {"alt", "meta", "super"}),
        *(f"f{value}" for value in range(1, 21)),
        "capslock",
        "function",
        "option",
        "rightcontrol",
        "rightoption",
        "rightshift",
    }
)
_MACOS_VISUAL_KEY_ALIASES = {
    **_COMMON_VISUAL_KEY_ALIASES,
    "alt": "option",
    "fn": "function",
    "meta": "command",
    "super": "command",
    "win": "command",
}


async def _retry_cleanup(stop: asyncio.Event) -> None:
    while not stop.is_set():
        await asyncio.to_thread(physical_input_authority.retry_cleanup)
        try:
            await asyncio.wait_for(stop.wait(), timeout=CLEANUP_RETRY_SECONDS)
        except TimeoutError:
            pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    config = get_runtime_config()
    app.state.runtime_config = config
    clock = SystemClock()
    app.state.clock = clock
    scheduler = BoundedResourceScheduler(
        clock=clock,
        physical_input=physical_input_authority,
        pending_global_max=config.scheduler_pending_global_max,
        pending_owner_max=config.scheduler_pending_owner_max,
        pending_resource_max=config.scheduler_pending_resource_max,
        resource_entries_max=config.scheduler_resource_entries_max,
    )
    desktop_key = resolve_desktop_resource_key()
    if desktop_key is not None:
        scheduler.register_resource(
            desktop_key,
            identity_authority.service_instance_id,
        )
        scheduler.register_resource(
            clipboard_resource_key_for_desktop(desktop_key),
            identity_authority.service_instance_id,
        )
    scheduler.startup()
    app.state.scheduler = scheduler
    visual_adapter = None
    visual_provider = None
    visual_platform = None
    visual_valid_keys = frozenset()
    visual_key_aliases = {}
    semantic_provider = None
    semantic_handler_factory = None
    current_platform = platform.system()
    if current_platform == "Darwin":
        from computer_controller.platforms.macos.native import MacVisualNative
        from computer_controller.platforms.macos.semantic import (
            MACOS_AX_PROVIDER,
            mac_ax_semantic_handler_factory,
        )
        from computer_controller.platforms.macos.visual import (
            MACOS_PROVIDER,
            MacVisualAdapter,
        )

        visual_adapter = MacVisualAdapter(
            native=MacVisualNative(),
            scheduler=scheduler,
        )
        visual_provider = MACOS_PROVIDER
        visual_platform = AdapterPlatform.MACOS
        visual_valid_keys = _MACOS_VISUAL_KEYS
        visual_key_aliases = _MACOS_VISUAL_KEY_ALIASES
        semantic_provider = MACOS_AX_PROVIDER
        semantic_handler_factory = mac_ax_semantic_handler_factory
    elif current_platform == "Linux":
        from computer_controller.platforms.linux.semantic import (
            LINUX_ATSPI_PROVIDER,
            linux_atspi_semantic_handler_factory,
        )
        from computer_controller.platforms.linux.visual import (
            LINUX_PROVIDER,
            LinuxVisualAdapter,
        )
        from computer_controller.platforms.linux.hyprland import (
            create_linux_visual_native,
        )

        linux_native = create_linux_visual_native()
        visual_adapter = LinuxVisualAdapter(
            native=linux_native,
            scheduler=scheduler,
        )
        visual_provider = getattr(linux_native, "provider", LINUX_PROVIDER)
        visual_platform = AdapterPlatform.LINUX
        visual_valid_keys = _LINUX_VISUAL_KEYS
        visual_key_aliases = _COMMON_VISUAL_KEY_ALIASES
        semantic_provider = LINUX_ATSPI_PROVIDER
        semantic_handler_factory = linux_atspi_semantic_handler_factory
    elif current_platform == "Windows":
        from computer_controller.platforms.windows.semantic import (
            WINDOWS_UIA_PROVIDER,
            windows_uia_semantic_handler_factory,
        )
        from computer_controller.platforms.windows.native import (
            WINDOWS_PROVIDER,
            WindowsVisualNative,
        )
        from computer_controller.platforms.windows.visual import (
            WindowsVisualAdapter,
        )

        visual_adapter = WindowsVisualAdapter(
            native=WindowsVisualNative(),
            scheduler=scheduler,
        )
        visual_provider = WINDOWS_PROVIDER
        visual_platform = AdapterPlatform.WINDOWS
        visual_valid_keys = _WINDOWS_VISUAL_KEYS
        visual_key_aliases = _WINDOWS_VISUAL_KEY_ALIASES
        semantic_provider = WINDOWS_UIA_PROVIDER
        semantic_handler_factory = windows_uia_semantic_handler_factory
    app.state.visual_adapter = visual_adapter
    root_registry = BoundedRootRegistry(
        identities=identity_authority,
        clock=clock,
        max_entries=config.root_registry_entries_max,
        retired_ttl_ms=config.retired_root_ttl_ms,
        durable_grace_ms=config.durable_root_reconciliation_grace_ms,
        lifecycle_sink=RootSchedulerLifecycle(scheduler),
    )
    app.state.root_registry = root_registry
    artifact_directory = tempfile.TemporaryDirectory(
        prefix=(
            "noca-computer-interaction-artifacts-"
            f"{identity_authority.service_instance_id}-"
        )
    )
    artifact_root = Path(artifact_directory.name)
    artifact_store = BaseArtifactStore(
        root=artifact_root,
        identities=identity_authority,
        clock=clock,
        count_max=config.visual_states_global,
        bytes_max=config.visual_bytes_max,
        staging_count_max=config.visual_states_global + 1,
        staging_bytes_max=config.visual_bytes_max * 2,
    )

    def root_is_current(
        root_id: str,
        principal_hash: str,
        root_generation: int,
    ) -> bool:
        record = root_registry.lookup(root_id, principal_hash)
        return bool(
            record is not None
            and record.lifecycle == RootLifecycle.ACTIVE
            and record.descriptor.root_generation == root_generation
        )

    visual_state_store = VisualStateStore(
        service_instance_id=identity_authority.service_instance_id,
        clock=clock,
        limits=visual_state_limits(config),
        root_validator=root_is_current,
        on_eviction=artifact_store.delete_state_artifacts,
    )
    semantic_service = None

    def release_native_look(owner) -> None:
        if semantic_service is not None:
            semantic_service.release_native_look(owner)

    semantic_state_store = SemanticStateStore(
        service_instance_id=identity_authority.service_instance_id,
        clock=clock,
        limits=semantic_state_limits(config),
        root_validator=root_is_current,
        release_native_look=release_native_look,
    )
    app.state.base_artifact_store = artifact_store
    app.state.artifact_service = Phase1ArtifactService(artifact_store)
    app.state.semantic_state_store = semantic_state_store
    app.state.visual_state_store = visual_state_store
    app.state.root_discovery = RootDiscoveryService(
        root_registry,
        identity_authority.service_instance_id,
        desktop_resource_key=desktop_key,
    )
    semantic_worker = None
    if semantic_handler_factory is not None:
        semantic_worker = Slot0SemanticWorkerSupervisor(
            clock=clock,
            client_factory=lambda generation: PipeSemanticWorkerClient(
                generation=generation,
                clock=clock,
                handler_factory=semantic_handler_factory,
                transport_grace_ms=config.ax_deadline_transport_grace_ms,
            ),
            pending_max=config.ax_pending_per_worker_max,
        )
        semantic_reader = CachedSemanticReader(
            semantic_state_store,
            SemanticCursorCodec(secrets.token_bytes(32)),
            identity_authority.service_instance_id,
        )
        semantic_service = SemanticObservationService(
            identities=identity_authority,
            clock=clock,
            scheduler=scheduler,
            state_store=semantic_state_store,
            worker=semantic_worker,
            reader=semantic_reader,
            state_ttl_ms=config.semantic_state_ttl_ms,
            nodes_max=config.semantic_nodes_max,
            depth_max=config.semantic_depth_max,
            outline_nodes_max=config.progressive_page_nodes_max,
        )
    app.state.semantic_worker = semantic_worker
    app.state.semantic_provider = semantic_provider
    app.state.semantic_service = semantic_service
    visual_binding = None
    visual_capture = None
    if (
        visual_adapter is not None
        and visual_provider is not None
        and visual_platform is not None
        and desktop_key is not None
    ):
        visual_preflight = VisualPreflightService(
            adapter=visual_adapter,
            config=config,
        )
        visual_capture = VisualCaptureService(
            adapter=visual_adapter,
            state_store=visual_state_store,
            artifact_store=artifact_store,
            identities=identity_authority,
            clock=clock,
            config=config,
        )
        visual_binding = VisualExecutionBinding(
            provider=visual_provider,
            platform=visual_platform,
            adapter=visual_adapter,
            preflight=visual_preflight,
        )
        app.state.visual_preflight = visual_preflight
    app.state.visual_capture = visual_capture

    def visual_planning(root):
        if (
            visual_adapter is None
            or visual_provider is None
            or desktop_key is None
            or root.descriptor.provider != visual_provider
        ):
            return None
        return VisualPlanningSnapshot(
            provider=visual_provider,
            capabilities=visual_adapter.capabilities(),
            desktop_resource_key=desktop_key,
            valid_keys=visual_valid_keys,
            key_aliases=visual_key_aliases,
            geometry_tolerance_px=config.visual_geometry_tolerance_px,
        )

    def semantic_planning():
        if semantic_worker is None or semantic_provider is None:
            return None
        return SemanticWorkerSnapshot(
            provider=semantic_provider,
            slot_id=semantic_worker.slot_id,
            generation=semantic_worker.generation,
        )

    reconciler = StrictReconciler(
        semantic_state_store=semantic_state_store,
        visual_state_store=visual_state_store,
        root_registry=root_registry,
        scheduler=scheduler,
        identities=identity_authority,
        clock=clock,
        semantic_worker=semantic_planning,
        visual=visual_planning,
        confidence_threshold=config.verification_confidence_threshold,
    )
    successor_service = BasicSuccessorService(
        clock=clock,
        semantic_state_store=semantic_state_store,
        visual_state_store=visual_state_store,
        semantic_service=semantic_service,
        visual_capture=visual_capture,
    )
    coordinator = ActionCoordinator(
        reconciler=reconciler,
        scheduler=scheduler,
        semantic_state_store=semantic_state_store,
        visual_state_store=visual_state_store,
        identities=identity_authority,
        clock=clock,
        successors=successor_service,
        semantic_service=semantic_service,
        visual=visual_binding,
    )
    idempotency_store = BoundedIdempotencyStore(
        service_instance_id=identity_authority.service_instance_id,
        clock=clock,
        records_max=config.idempotency_records_max,
        result_bytes_max=config.idempotency_result_bytes_max,
        ttl_ms=config.idempotency_ttl_ms,
        unfinished_response=idempotency_owner_lost_response(),
    )
    mutation_service = IdempotentMutationService(
        reconciler=reconciler,
        coordinator=coordinator,
        store=idempotency_store,
        clock=clock,
    )
    app.state.reconciler = reconciler
    app.state.successor_service = successor_service
    app.state.coordinator = coordinator
    app.state.idempotency_store = idempotency_store
    app.state.mutation_service = mutation_service
    app.state.http_service = Phase1HttpApplicationService(
        identities=identity_authority,
        clock=clock,
        scheduler=scheduler,
        root_discovery=app.state.root_discovery,
        visual_adapter=visual_adapter,
        visual_provider=visual_provider,
        visual_platform=visual_platform,
        visual_capture=visual_capture,
        semantic_worker=semantic_worker,
        semantic_provider=semantic_provider,
        semantic_service=semantic_service,
    )
    diagnostics_service = Phase1DiagnosticsService(
        identities=identity_authority,
        clock=clock,
        config=config,
        semantic_worker=semantic_worker,
        semantic_provider=semantic_provider,
        semantic_state_store=semantic_state_store,
        root_registry=root_registry,
        visual_adapter=visual_adapter,
        visual_platform=visual_platform,
        visual_provider=visual_provider,
        valid_keys=visual_valid_keys,
        key_aliases=visual_key_aliases,
    )
    app.state.diagnostics_service = diagnostics_service
    app.state.health_service = Phase1HealthService(
        clock=clock,
        service_instance_id=identity_authority.service_instance_id,
        root_registry=root_registry,
        visual_adapter=visual_adapter,
        physical_authority=physical_input_authority,
        desktop_resource_key=resolve_desktop_resource_key,
        input_backend_status=get_input_backend_status,
        semantic_required=current_platform in {"Darwin", "Linux", "Windows"},
        semantic_probe=lambda: (
            diagnostics_service.accessibility_capabilities().ready_worker_count
            > 0
        ),
    )
    physical_input_authority.startup()
    stop = asyncio.Event()
    retry_task = asyncio.create_task(_retry_cleanup(stop))
    try:
        yield
    finally:
        stop.set()
        await retry_task
        await asyncio.to_thread(mutation_service.shutdown)
        deadline = time.monotonic_ns() + SHUTDOWN_TIMEOUT_NS
        if visual_adapter is not None:
            await asyncio.to_thread(visual_adapter.close)
        await asyncio.to_thread(semantic_state_store.shutdown)
        if semantic_worker is not None:
            await asyncio.to_thread(semantic_worker.close)
        await asyncio.to_thread(visual_state_store.shutdown)
        await asyncio.to_thread(artifact_store.shutdown)
        await asyncio.to_thread(artifact_directory.cleanup)
        await asyncio.to_thread(scheduler.shutdown, deadline)
        results = await asyncio.to_thread(
            physical_input_authority.shutdown, deadline
        )
        if any(
            result.status.value not in {"completed", "not_needed"}
            for result in results
        ):
            logger.error("Physical-input shutdown left unresolved cleanup")
