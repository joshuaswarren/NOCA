"""Linux platform adapters."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .semantic import (
        LINUX_ATSPI_PROVIDER,
        AtspiActionDescriptor,
        AtspiChildren,
        AtspiTextValue,
        LinuxAtspiBackend,
        LinuxAtspiDeadlineExceeded,
        LinuxAtspiNativeError,
        LinuxAtspiSemanticWorker,
        PyGObjectAtspiBackend,
        linux_atspi_semantic_handler_factory,
    )

__all__ = [
    "LINUX_ATSPI_PROVIDER",
    "AtspiActionDescriptor",
    "AtspiChildren",
    "AtspiTextValue",
    "LinuxAtspiBackend",
    "LinuxAtspiDeadlineExceeded",
    "LinuxAtspiNativeError",
    "LinuxAtspiSemanticWorker",
    "PyGObjectAtspiBackend",
    "linux_atspi_semantic_handler_factory",
]


def __getattr__(name: str):
    if name not in __all__:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from . import semantic

    return getattr(semantic, name)
