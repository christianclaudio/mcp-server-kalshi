"""Deprecated whole-cent fields and their fixed-point dollar replacements.

Kalshi OpenAPI v3.40.0 (https://docs.kalshi.com/openapi.yaml) marks value and revenue
on a settlement, portfolio_value on the balance and total_resting_order_value on the
resting-order total as deprecated, and adds value_dollars, revenue_dollars,
portfolio_value_dollars and total_resting_order_value_dollars. Changelog, December 3,
2026 (https://docs.kalshi.com/changelog): "They keep their current behavior and have no
removal date yet." The client does not read or rewrite any of them, so each response
reaches the tool caller exactly as Kalshi sent it, old and new fields together. Offline
mocks; the bodies follow the v3.40.0 response schemas.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import httpx
import pytest
from conftest import handler_result

from mcp_server_kalshi import server
from mcp_server_kalshi.kalshi_client.client import KalshiAPIClient

# GetSettlementsResponse / Settlement: a scalar market settled at a fraction of a cent.
# value and revenue round down to whole cents; the dollar fields do not.
SCALAR_SETTLEMENT: dict[str, Any] = {
    "ticker": "KXSCALAR-26DEC-T1",
    "exchange_index": 0,
    "event_ticker": "KXSCALAR-26DEC",
    "market_result": "scalar",
    "yes_count_fp": "1.00",
    "yes_total_cost_dollars": "0.4000",
    "no_count_fp": "0.00",
    "no_total_cost_dollars": "0.0000",
    "revenue": 0,
    "revenue_dollars": "0.0081",
    "settled_time": "2026-12-03T15:00:00Z",
    "fee_cost": "0.0100",
    "value": 0,
    "value_dollars": "0.0081",
}

# The spec: value and value_dollars are both omitted when the market has no recorded
# settlement value. That is not a payout of "0.0000".
NO_VALUE_SETTLEMENT: dict[str, Any] = {
    key: val
    for key, val in SCALAR_SETTLEMENT.items()
    if key not in {"value", "value_dollars"}
}

# GetBalanceResponse
BALANCE: dict[str, Any] = {
    "balance": 12345,
    "balance_dollars": "123.4500",
    "portfolio_value": 6789,
    "portfolio_value_dollars": "67.8900",
    "updated_ts": 1796313600,
}

# GetPortfolioRestingOrderTotalValueResponse
RESTING_TOTAL: dict[str, Any] = {
    "total_resting_order_value": 250,
    "total_resting_order_value_dollars": "2.5000",
    "resting_order_value_breakdown": [{"exchange_index": 0, "balance": "2.5000"}],
}

PREFIX = "/trade-api/v2/portfolio"

# The response bodies by URL path, and every request the client sent.
Wire = tuple[dict[str, Any], list[httpx.Request]]


@pytest.fixture
def wire(
    make_client: Callable[..., tuple[KalshiAPIClient, list[httpx.Request]]],
    rsa_key_file: str,
    monkeypatch: pytest.MonkeyPatch,
) -> Wire:
    """Point the server at a signed client whose transport answers from a dict."""
    bodies: dict[str, Any] = {}

    def _respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=bodies[request.url.path])

    client, requests = make_client(
        _respond, api_key="key-id", private_key_path=rsa_key_file
    )
    monkeypatch.setattr(server, "kalshi_client", client)
    return bodies, requests


async def test_settlements_keep_deprecated_and_dollar_fields(wire: Wire) -> None:
    bodies, requests = wire
    bodies[f"{PREFIX}/settlements"] = {
        "settlements": [SCALAR_SETTLEMENT],
        "cursor": "c1",
    }
    out = handler_result(await server.handle_call_tool("get_settlements", {}))
    assert out == {"settlements": [SCALAR_SETTLEMENT], "cursor": "c1"}
    row = out["settlements"][0]
    # The rounded-down cents and the exact dollars arrive side by side, unchanged.
    assert (row["value"], row["value_dollars"]) == (0, "0.0081")
    assert (row["revenue"], row["revenue_dollars"]) == (0, "0.0081")
    assert requests[-1].url.path == f"{PREFIX}/settlements"


async def test_settlement_without_a_value_gets_none_invented(wire: Wire) -> None:
    bodies, _requests = wire
    bodies[f"{PREFIX}/settlements"] = {"settlements": [NO_VALUE_SETTLEMENT]}
    out = handler_result(await server.handle_call_tool("get_settlements", {}))
    row = out["settlements"][0]
    assert "value" not in row
    assert "value_dollars" not in row
    assert row["revenue_dollars"] == "0.0081"
    assert "cursor" not in out


async def test_balance_keeps_deprecated_and_dollar_fields(wire: Wire) -> None:
    bodies, _requests = wire
    bodies[f"{PREFIX}/balance"] = BALANCE
    out = handler_result(await server.handle_call_tool("get_balance", {}))
    assert out == BALANCE


async def test_resting_order_total_keeps_deprecated_and_dollar_fields(
    wire: Wire,
) -> None:
    bodies, _requests = wire
    bodies[f"{PREFIX}/summary/total_resting_order_value"] = RESTING_TOTAL
    out = handler_result(
        await server.handle_call_tool("get_total_resting_order_value", {})
    )
    assert out == RESTING_TOTAL


def test_resting_order_total_text_names_the_dollar_field() -> None:
    """The tool text and the client docstring name the current field, not a unit."""
    tools = {tool.name: tool for tool in server.ToolRegistry.get_tools()}
    description = tools["get_total_resting_order_value"].description
    assert description is not None
    assert "total_resting_order_value_dollars" in description
    assert "deprecated" in description
    assert "cents" not in description
    doc = KalshiAPIClient.get_total_resting_order_value.__doc__
    assert doc is not None
    assert "total_resting_order_value_dollars" in doc
    assert "cents" not in doc
