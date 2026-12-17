"""Offline wire tests for the three read tools added from Kalshi OpenAPI 3.40.0."""

from __future__ import annotations

import httpx
import pytest
from conftest import handler_result

from mcp_server_kalshi import server


@pytest.fixture
def wire(make_client, rsa_key_file, monkeypatch):
    """Install an authenticated mock-transport client as ``server.kalshi_client``."""
    bodies = {
        "/trade-api/v2/dlp_programs": {
            "bidding_periods": [],
            "incentivized_series": [],
        },
        "/trade-api/v2/portfolio/order_group_multipliers": {
            "order_group_multipliers": [{"market_ticker": "MKT", "multiplier": 2}]
        },
        "/trade-api/v2/communications/quotes/stats": {
            "single": {
                "accepted_count": 1,
                "confirmed_count": 1,
                "penalized_count": 0,
            },
            "batch": {
                "accepted_count": 0,
                "confirmed_count": 0,
                "penalized_count": 0,
            },
        },
    }

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=bodies[req.url.path])

    client, requests = make_client(
        handler,
        api_key="key-id",
        private_key_path=rsa_key_file,
    )
    monkeypatch.setattr(server, "kalshi_client", client)
    return requests, bodies


async def _call(name: str, args: dict) -> object:
    return await server.ToolRegistry.get_handler(name)(args)


def _q(req: httpx.Request) -> dict[str, str]:
    return dict(req.url.params)


async def test_get_dlp_programs_calls_path_and_returns_response(wire) -> None:
    requests, bodies = wire
    result = await _call("get_dlp_programs", {})
    assert requests[-1].method == "GET"
    assert requests[-1].url.path == "/trade-api/v2/dlp_programs"
    assert _q(requests[-1]) == {}
    assert handler_result(result) == bodies["/trade-api/v2/dlp_programs"]


async def test_get_order_group_multipliers_omitted_subaccount_sends_none(wire) -> None:
    requests, bodies = wire
    result = await _call("get_order_group_multipliers", {})
    assert requests[-1].method == "GET"
    assert requests[-1].url.path == "/trade-api/v2/portfolio/order_group_multipliers"
    assert "subaccount" not in _q(requests[-1])
    assert (
        handler_result(result)
        == bodies["/trade-api/v2/portfolio/order_group_multipliers"]
    )


async def test_get_order_group_multipliers_explicit_subaccount_is_sent(wire) -> None:
    requests, _bodies = wire
    await _call("get_order_group_multipliers", {"subaccount": 2})
    assert _q(requests[-1]) == {"subaccount": "2"}


async def test_get_quote_stats_calls_path_and_returns_response(wire) -> None:
    requests, bodies = wire
    result = await _call("get_quote_stats", {})
    assert requests[-1].method == "GET"
    assert requests[-1].url.path == "/trade-api/v2/communications/quotes/stats"
    assert _q(requests[-1]) == {}
    assert handler_result(result) == bodies["/trade-api/v2/communications/quotes/stats"]
