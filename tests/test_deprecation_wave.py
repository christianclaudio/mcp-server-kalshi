"""Kalshi OpenAPI v3.39.0 deprecations.

* ``get_market_rules`` reads ``latest_expiration_time`` (changelog, Nov 19, 2026: the
  market field ``expiration_time`` was removed).
* ``get_quote`` is gone; ``get_rfq_quote`` replaces it (changelog, Jul 9, 2026).
* ``creator_user_id``, ``quote_creator_user_id`` and ``rfq_creator_user_id`` are gone;
  ``user_filter=self`` and ``rfq_user_filter=self`` replace them (changelog, May 1, 2026).

Source: https://docs.kalshi.com/openapi.yaml and https://docs.kalshi.com/changelog.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from conftest import FakeClient, handler_result
from pydantic import ValidationError

from mcp_server_kalshi import server
from mcp_server_kalshi.kalshi_client.client import KalshiAPIClient
from mcp_server_kalshi.kalshi_client.schemas import ListQuotesRequest, ListRFQsRequest
from mcp_server_kalshi.profiles import (
    FULL_ONLY_TOOLS,
    MARKETS_TOOLS,
    PORTFOLIO_TOOLS,
)
from mcp_server_kalshi.server import create_server

PROFILES = ("full", "readonly", "markets", "portfolio")

# SYNTHETIC fixture. The field names and the date-time type follow the Market schema in
# Kalshi OpenAPI v3.39.0 (`latest_expiration_time`: string, format date-time). The
# values are made up; the OpenAPI document publishes no example for this field. The
# removed `expiration_time` is included on purpose, to show it is never read.
SYNTHETIC_LATEST_EXPIRATION_TIME = "2000-01-01T00:00:00Z"
SYNTHETIC_REMOVED_EXPIRATION_TIME = "1999-12-31T00:00:00Z"
SYNTHETIC_MARKET: dict[str, Any] = {
    "market": {
        "ticker": "SYNTH-MKT",
        "event_ticker": "SYNTH-EVT",
        "title": "Synthetic market",
        "status": "active",
        "latest_expiration_time": SYNTHETIC_LATEST_EXPIRATION_TIME,
        "expiration_time": SYNTHETIC_REMOVED_EXPIRATION_TIME,
        "can_close_early": True,
        "settlement_timer_seconds": 60,
        "rules_primary": "Synthetic primary rules.",
        "rules_secondary": "Synthetic secondary rules.",
    }
}


async def test_get_market_rules_returns_latest_expiration_time(monkeypatch) -> None:
    fake = FakeClient(
        get_market=SYNTHETIC_MARKET,
        get_series={"series": {}},
        get_event={"event": {}},
    )
    monkeypatch.setattr(server, "kalshi_client", fake)
    handler = server.ToolRegistry.get_handler("get_market_rules")
    out = handler_result(await handler({"ticker": "SYNTH-MKT"}))
    assert out["latest_expiration_time"] == SYNTHETIC_LATEST_EXPIRATION_TIME
    assert "expiration_time" not in out
    assert SYNTHETIC_REMOVED_EXPIRATION_TIME not in str(out)


@pytest.mark.parametrize("profile", PROFILES)
async def test_get_quote_is_absent_from_every_profile(profile: str) -> None:
    names = {tool.name for tool in await create_server(profile=profile).list_tools()}
    assert "get_quote" not in names
    if profile in ("full", "readonly"):
        assert "get_rfq_quote" in names


async def test_get_quote_is_absent_under_the_read_only_gate(monkeypatch) -> None:
    monkeypatch.setattr("mcp_server_kalshi.server.settings.KALSHI_READONLY", True)
    names = {tool.name for tool in await create_server(profile="full").list_tools()}
    assert "get_quote" not in names
    assert "get_rfq_quote" in names


def test_get_quote_is_gone_from_registry_allowlists_and_client() -> None:
    with pytest.raises(ValueError, match="Unknown tool: get_quote"):
        server.ToolRegistry.get_handler("get_quote")
    assert "get_quote" not in {tool.name for tool in server.ToolRegistry.get_tools()}
    assert "get_quote" not in (FULL_ONLY_TOOLS | MARKETS_TOOLS | PORTFOLIO_TOOLS)
    assert not hasattr(KalshiAPIClient, "get_quote")
    assert not hasattr(server, "handle_get_quote")


def _only_self(prop: dict[str, Any]) -> bool:
    """A one-value Literal publishes as `const` (or `enum`): only `self` is allowed."""
    return prop.get("const") == "self" or prop.get("enum") == ["self"]


def test_published_schemas_drop_the_creator_filters() -> None:
    tools = {tool.name: tool for tool in server.ToolRegistry.get_tools()}
    rfqs = tools["list_rfqs"].input_schema["properties"]
    quotes = tools["list_quotes"].input_schema["properties"]
    assert "creator_user_id" not in rfqs
    assert rfqs["user_filter"]["type"] == "string"
    assert _only_self(rfqs["user_filter"])
    for removed in ("quote_creator_user_id", "rfq_creator_user_id"):
        assert removed not in quotes
    for kept in ("user_filter", "rfq_user_filter"):
        assert quotes[kept]["type"] == "string"
        assert _only_self(quotes[kept])
    for tool in (tools["list_rfqs"], tools["list_quotes"]):
        assert "creator_user_id is" not in (tool.description or "")
        assert "deprecated" not in (tool.description or "")


@pytest.mark.parametrize(
    ("model", "old_name", "replacement"),
    [
        (ListRFQsRequest, "creator_user_id", "user_filter=self"),
        (ListQuotesRequest, "quote_creator_user_id", "user_filter=self"),
        (ListQuotesRequest, "rfq_creator_user_id", "rfq_user_filter=self"),
    ],
)
def test_removed_creator_filters_are_rejected_naming_the_replacement(
    model: type[ListRFQsRequest] | type[ListQuotesRequest],
    old_name: str,
    replacement: str,
) -> None:
    message = f"{old_name} is no longer supported; use {replacement} instead."
    with pytest.raises(ValidationError) as excinfo:
        model(**{old_name: "user-1"})
    assert message in str(excinfo.value)
    # Rejected even when a valid filter is also present, and even with a null value.
    with pytest.raises(ValidationError, match="is no longer supported"):
        model(**{old_name: None, "user_filter": "self"})


def test_filter_validators_accept_valid_requests_and_non_dict_input() -> None:
    assert ListRFQsRequest(user_filter="self").user_filter == "self"
    both = ListQuotesRequest(user_filter="self", rfq_user_filter="self")
    assert (both.user_filter, both.rfq_user_filter) == ("self", "self")
    # A non-dict payload passes the before-validators untouched and fails on type.
    with pytest.raises(ValidationError, match="valid dictionary"):
        ListRFQsRequest.model_validate("not a dict")
    with pytest.raises(ValidationError, match="valid dictionary"):
        ListQuotesRequest.model_validate(["not", "a", "dict"])
    with pytest.raises(ValidationError):
        ListQuotesRequest(user_filter="all")


@pytest.fixture
def wire(make_client, rsa_key_file, monkeypatch):
    def _respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True})

    client, requests = make_client(
        _respond, api_key="key-id", private_key_path=rsa_key_file
    )
    monkeypatch.setattr(server, "kalshi_client", client)
    return requests


async def test_user_filter_is_passed_through_on_the_wire(wire) -> None:
    await server.ToolRegistry.get_handler("list_rfqs")({"user_filter": "self"})
    sent = wire[-1]
    assert sent.url.path == "/trade-api/v2/communications/rfqs"
    assert dict(sent.url.params) == {"user_filter": "self"}

    await server.ToolRegistry.get_handler("list_quotes")(
        {"user_filter": "self", "rfq_user_filter": "self"}
    )
    sent = wire[-1]
    assert sent.url.path == "/trade-api/v2/communications/quotes"
    assert dict(sent.url.params) == {"user_filter": "self", "rfq_user_filter": "self"}


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("list_rfqs", {"creator_user_id": "u"}),
        ("list_quotes", {"quote_creator_user_id": "u"}),
        ("list_quotes", {"rfq_creator_user_id": "u"}),
    ],
)
async def test_removed_filters_send_no_request(
    wire, tool: str, args: dict[str, str]
) -> None:
    with pytest.raises(ValidationError, match="is no longer supported"):
        await server.ToolRegistry.get_handler(tool)(args)
    assert wire == []
