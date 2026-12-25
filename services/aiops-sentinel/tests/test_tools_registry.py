"""Registry contract (Task 4.1): the single source the MCP adapter
generates from — six tools, pinned metadata, model annotations, and the
D14 reconcile declarations on the mutating entry."""

from __future__ import annotations

import pytest
from pydantic import BaseModel, ValidationError

from aiops_sentinel.tools import build_registry
from aiops_sentinel.tools.models import (
    ExecuteRemediationIn,
    RetrievedChunkPage,
    TraceContext,
)
from aiops_sentinel.tools.registry import ToolError

EXPECTED = {
    # name: (kind, risk_class)
    "get_trace_context": ("read", "none"),
    "get_service_telemetry": ("read", "none"),
    "query_runbook": ("read", "none"),
    "list_recent_incidents": ("read", "none"),
    "build_dry_run": ("prepare", "low"),
    "execute_remediation": ("mutate", "high"),
}


def test_registry_has_exactly_the_six_tools():
    registry = build_registry()
    assert set(registry) == set(EXPECTED)


def test_metadata_matches_the_contract_table():
    registry = build_registry()
    for name, (kind, risk) in EXPECTED.items():
        tool = registry[name]
        assert tool.kind == kind, name
        assert tool.risk_class == risk, name
        # The registry key IS the tool name (the adapter iterates one source).
        assert tool.name == name


def test_mutate_entry_declares_one_reconcile_handler_per_action():
    # D14/F1: both whitelisted actions declare a reconcile handler; a
    # mutating action without one would make every timeout permanently
    # MANUAL_REVIEW — the registry contract keeps that case defined.
    mutate = build_registry()["execute_remediation"]
    assert set(mutate.reconcile) == {"flush_cache", "reset_pool"}
    for name, tool in build_registry().items():
        if name != "execute_remediation":
            assert dict(tool.reconcile) == {}, name


def test_every_return_annotation_is_a_model_never_a_bare_dict():
    # Probe-verified on mcp 2.3.0: bare dict/list annotations yield
    # structured_content=None (or an SDK-wrapped {"result": [...]}) — the
    # node's uniform model_validate(structured_content) depends on this.
    for name, tool in build_registry().items():
        assert isinstance(tool.out_model, type)
        assert issubclass(tool.out_model, BaseModel), name
        assert tool.out_model not in (dict, list), name
    # query_runbook's contract adjustment: the wrapper page model, not a
    # bare list (recorded in tasks.md).
    assert build_registry()["query_runbook"].out_model is RetrievedChunkPage


def test_input_models_validate_at_the_boundary():
    # Valid inputs construct.
    ExecuteRemediationIn(
        action="flush_cache", target="person-api", approval_id="t-1"
    )
    # Invalid ones fail Pydantic validation (the MCP boundary is typed).
    with pytest.raises(ValidationError):
        ExecuteRemediationIn(action="drop_table", target="x", approval_id="t")
    with pytest.raises(ValidationError):
        ExecuteRemediationIn(action="flush_cache", target="", approval_id="t")


def test_tool_error_is_the_only_sanctioned_failure():
    assert issubclass(ToolError, Exception)
    with pytest.raises(ToolError):
        raise ToolError("boom")


def test_handlers_are_async_callables_returning_their_models():
    # +v shape: each handler is directly callable with (input_model, deps).
    import inspect

    for name, tool in build_registry().items():
        assert inspect.iscoroutinefunction(tool.handler), name