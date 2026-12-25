"""Tool surface (Task 4.1): registry + handlers + models.

The MCP adapter (Task 4.2) generates the server from ``build_registry()`` —
no hand-maintained tool list exists anywhere else (single source, D6). The
graph's in-process client calls the same handlers through the protocol.
"""

from .registry import Retriever, ToolDef, ToolDeps, ToolError, build_registry

__all__ = ["Retriever", "ToolDef", "ToolDeps", "ToolError", "build_registry"]