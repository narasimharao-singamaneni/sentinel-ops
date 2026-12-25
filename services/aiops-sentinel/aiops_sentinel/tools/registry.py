"""Tool registry (D6) — the single source the MCP adapter (Task 4.2)
generates the server from. No hand-maintained tool list exists anywhere
else: the adapter iterates this registry, and the graph's in-process client
calls the same handlers through the protocol (the single-invocation-path
rule — there is nothing to duplicate, structurally).

Structure:
- ``ToolDef``: Pydantic input/output models + handler + metadata (kind
  read/prepare/mutate, risk class, per-action reconcile handlers for the
  mutating entry — D14/F1 pinning).
- ``ToolError``: the only sanctioned tool failure. The MCP surface renders
  it as ``is_error=True`` with ``structured_content=None`` (probe-verified
  on mcp 2.3.0); callers inspect ``is_error`` first and NEVER validate
  structured_content off an error result. No other exception may escape a
  handler — anything else would crash the adapter/transport layer.
- ``ToolDeps``: constructor-injected doubles per D12 (db connection,
  settings, httpx client, retriever). Tests inject ``httpx.MockTransport``
  and a ``Retriever`` stub; nothing reaches into privates.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

import aiosqlite
import httpx
from pydantic import BaseModel

from ..config import Settings
from .models import RetrievedChunk

class ToolError(Exception):
    """The only sanctioned tool failure (module docstring). Rendered by the
    MCP surface as ``is_error=True`` with ``structured_content=None``;
    handlers never raise anything else."""


class Retriever(Protocol):
    """D5 retrieval surface. Task 4.1 injects a stub; Task 5.2 swaps in
    ``Fts5Retriever`` (FTS5) — same protocol, no handler change."""

    async def search(self, query: str, k: int) -> list[RetrievedChunk]: ...


@dataclass(frozen=True)
class ToolDeps:
    """Everything a handler may touch, injected at construction (D12 —
    protocol injection, never patch-of-internals)."""

    db: aiosqlite.Connection
    settings: Settings
    http: httpx.AsyncClient
    retriever: Retriever


# reconcile(operation, deps) -> {"applied": True|False|None, "evidence": {...}}
# ``applied=None`` means undecidable (target unreachable / state
# uninterpretable) — the caller records UNKNOWN and the dashboard flag
# stands; a handler must NEVER return invented proof (F1).
ReconcileHandler = Callable[[dict[str, Any], ToolDeps], Awaitable[dict[str, Any]]]

ToolHandler = Callable[[BaseModel, ToolDeps], Awaitable[BaseModel]]


@dataclass(frozen=True)
class ToolDef:
    name: str
    description: str
    kind: Literal["read", "prepare", "mutate"]
    risk_class: Literal["none", "low", "high"]
    in_model: type[BaseModel]
    out_model: type[BaseModel]
    handler: ToolHandler
    # Mutating entry: one reconcile handler per whitelisted action (D14).
    # Read/prepare entries carry an empty mapping.
    reconcile: Mapping[str, ReconcileHandler] = field(default_factory=dict)


def build_registry() -> dict[str, ToolDef]:
    """The registry, keyed by tool name. Handlers are imported lazily so
    ``models``/``registry`` stay import-cheap and handler-side import
    cycles (handlers -> registry for ToolError/ToolDeps) stay one-way."""
    from . import handlers

    return {
        t.name: t
        for t in (
            handlers.get_trace_context_def(),
            handlers.get_service_telemetry_def(),
            handlers.query_runbook_def(),
            handlers.list_recent_incidents_def(),
            handlers.build_dry_run_def(),
            handlers.execute_remediation_def(),
        )
    }