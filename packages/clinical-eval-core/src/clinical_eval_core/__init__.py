"""Transport-agnostic clinical AI evaluation core."""

from __future__ import annotations

from .config import EvalCoreDefaults, configure_defaults, discover_repo_root, get_defaults
from .dashboard_data import build_dashboard_data, write_dashboard_data
from .transports import (
    ChatResult,
    EvalTransport,
    OpenAICompatibleClient,
    TransportSpec,
    collapse_turn_stream,
    create_transport,
    get_transport_spec,
    register_transport,
)

__all__ = [
    "ChatResult",
    "EvalCoreDefaults",
    "EvalTransport",
    "OpenAICompatibleClient",
    "TransportSpec",
    "build_dashboard_data",
    "collapse_turn_stream",
    "configure_defaults",
    "create_transport",
    "discover_repo_root",
    "get_defaults",
    "get_transport_spec",
    "register_transport",
    "write_dashboard_data",
]
