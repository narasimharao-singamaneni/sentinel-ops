"""MCP adapter (D6, Task 4.2) — the registry is the single source.

Generates the MCP server from ``build_registry()``: no hand-maintained tool
list exists anywhere else (the v1 divergence disease is structurally
impossible). Each ``ToolDef`` becomes one MCP tool:

- **Input schema** — synthesized from ``in_model``'s fields as FLAT
  parameters (the execute node's pinned call shape
  ``{"action", "target", "approval_id"}`` requires flat arguments; a nested
  ``{"inp": {...}}`` wrapper would break it). Constraints the model carries
  beyond types (``ge``/``le``/``min_length``) are enforced by the wrapper's
  ``model_validate`` and bridged into readable ``is_error`` results — the
  wire schema stays a truthful type-level preview (``Literal`` enums ride
  it for free).
- **Output schema** — ``out_model`` as the return annotation. The annotation
  IS the output schema (design Interfaces): a bare ``-> dict`` yields
  ``structured_content=None`` even on success, so every entry annotates a
  Pydantic model — ``test_tools_mcp`` pins the trap and the positive.
- **Deps** — resolved per call through ``deps_provider`` (api.py binds it to
  ``app.state.tool_deps``; tests inject their own). The server object is
  built at import; the deps live at request time.

Error discipline (design Interfaces "MCP tools"): ``registry.ToolError`` is
bridged to the SDK's ``ToolError`` so the message reaches the caller as an
``is_error=True`` result with ``structured_content=None`` (probe-verified on
mcp 2.3.0: the SDK prefixes ``Error executing tool <name>:``). Anything
else a handler raises is a bug: the SDK wraps it as ``UnexpectedToolError``
and the crash detail never reaches the client — bugs stay visible in the
server log, never laundered into a plausible tool message, and never raised
through the graph.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError as McpToolError
from pydantic import BaseModel, ValidationError

from .registry import ToolDef, ToolDeps, ToolError, build_registry

#: Resolves the per-call ``ToolDeps`` (D6: the server is built at import,
#: the deps live at request time — api.py binds this to app.state.tool_deps).
DepsProvider = Callable[[], ToolDeps]

SERVER_NAME = "sentinel-ops"  # design D6 sketch


def _synthesize_signature(tool: ToolDef) -> inspect.Signature:
    """Flat parameters from the input model + the output model as the return
    annotation. ``__signature__`` is what the SDK's func_metadata reads —
    the wrapper's own ``**kwargs`` signature never reaches the schema."""
    params: list[inspect.Parameter] = []
    for fname, field in tool.in_model.model_fields.items():
        default = inspect.Parameter.empty if field.is_required() else field.default
        params.append(
            inspect.Parameter(
                fname,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                annotation=field.annotation,
                default=default,
            )
        )
    return inspect.Signature(params, return_annotation=tool.out_model)


def _make_tool_function(tool: ToolDef, deps_provider: DepsProvider) -> Callable[..., Any]:
    signature = _synthesize_signature(tool)

    async def tool_fn(**kwargs: Any) -> BaseModel:
        try:
            inp = tool.in_model.model_validate(kwargs)
        except ValidationError as exc:
            # Constraints the wire schema's type-level preview does not
            # carry (ge/le/min_length): rejected here, readably — never a
            # crash, never a raise through the graph.
            raise McpToolError(f"{tool.name}: input rejected: {exc}") from exc
        deps = deps_provider()
        try:
            return await tool.handler(inp, deps)
        except ToolError as exc:
            # The bridge (module docstring): registry.ToolError -> SDK
            # ToolError, so the message reaches the caller as is_error.
            raise McpToolError(str(exc)) from exc

    tool_fn.__name__ = tool.name
    tool_fn.__qualname__ = tool.name
    tool_fn.__signature__ = signature  # type: ignore[attr-defined]
    tool_fn.__doc__ = tool.description
    return tool_fn


def build_mcp_server(
    deps_provider: DepsProvider, *, name: str = SERVER_NAME
) -> MCPServer:
    """The MCP server generated from the registry — the only tool list
    there is. Consumers: api.py mounts its streamable-HTTP app at "/" (D6);
    the graph's in-process ``Client(mcp_server, raise_exceptions=True)`` is
    the single invocation path (D6 — there is nothing to duplicate)."""
    server = MCPServer(name)
    for tool in build_registry().values():
        server.add_tool(
            _make_tool_function(tool, deps_provider),
            name=tool.name,
            description=tool.description,
        )
    return server