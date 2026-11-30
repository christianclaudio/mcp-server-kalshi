"""Offline guards the read-only live run relies on.

``KALSHI_READONLY`` refuses every write tool before any request, and
``get_order_queue_positions`` refuses a call with neither filter, which the
production API answers with 400.
"""

from __future__ import annotations

from typing import Any

import pytest

from mcp_server_kalshi import server
from mcp_server_kalshi.kalshi_client.schemas import GetOrderQueuePositionsRequest
from tests.fake_network import FakeNetwork

WRITE_TOOLS = (
    "create_order",
    "cancel_order",
    "amend_order",
    "decrease_order",
    "batch_create_orders",
    "batch_cancel_orders",
    "cancel_order_group",
)
NEED_FILTER = "Provide market_tickers or event_ticker."


def test_write_tools_are_exactly_the_non_read_only_tools() -> None:
    writes = {
        name
        for name, (tool, _) in server.ToolRegistry._tools.items()
        if not server._is_read_only(tool.annotations)
    }
    assert writes == set(WRITE_TOOLS)


@pytest.mark.parametrize("name", WRITE_TOOLS)
async def test_readonly_refuses_each_write_tool_with_no_request(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.setattr(server.settings, "KALSHI_READONLY", True)
    net = FakeNetwork()
    with net.patches():
        with pytest.raises(ValueError, match="read-only mode"):
            server.ToolRegistry.get_handler(name)
        content = await server.handle_call_tool(name, {"confirm": True})
    assert content[0].text.startswith(f"Error in {name}:")
    assert "read-only mode" in content[0].text
    assert net.attempts == []


@pytest.mark.parametrize(
    "args",
    [
        {},
        {"subaccount": 0},
        {"market_tickers": ""},
        {"event_ticker": "   "},
        {"market_tickers": " ", "event_ticker": ""},
    ],
)
async def test_queue_positions_without_a_filter_is_refused_before_any_request(
    args: dict[str, Any],
) -> None:
    net = FakeNetwork()
    with net.patches():
        content = await server.handle_call_tool("get_order_queue_positions", args)
    assert content[0].text.startswith("Error in get_order_queue_positions:")
    assert NEED_FILTER in content[0].text
    assert net.attempts == []


@pytest.mark.parametrize("args", [{"market_tickers": "T1"}, {"event_ticker": "E1"}])
def test_queue_positions_accepts_either_filter(args: dict[str, Any]) -> None:
    assert GetOrderQueuePositionsRequest(**args).model_dump(exclude_none=True) == args


def test_queue_positions_schema_still_lists_both_filters_as_optional() -> None:
    schema = GetOrderQueuePositionsRequest.model_json_schema()
    assert "required" not in schema
    assert {"market_tickers", "event_ticker", "subaccount"} <= set(schema["properties"])
