"""End-to-end live testing across all dynamically discovered Kalshi MCP tools."""

from __future__ import annotations

import json
import re
import sys
import time
from typing import Any

import pytest

from mcp_server_kalshi.config import get_settings
from mcp_server_kalshi.server import ToolRegistry, handle_call_tool, kalshi_client

ACTIVE_MARKET_STATUSES = frozenset({"open", "active"})
MULTIVARIATE_TICKER_PREFIX = "KXMVE"
MISSING_CREDENTIALS_TEXT = "needs a Kalshi API key"

# A 403 passes only for these tools, and only when the text also carries
# permission_denied. The account is not an FCM member.
PERMISSION_DENIED_OK = frozenset(
    {
        "get_total_resting_order_value",
        "get_fcm_event_contract_daily_cap",
        "get_fcm_fills",
        "get_fcm_orders",
        "get_fcm_positions",
        "list_fcm_subtraders",
    }
)

# list_quotes is called with the spec's self filter (user_filter=self), which now returns
# the caller's quotes. The creator ID filters were removed from this server, so they are
# never sent. Kalshi used to answer 403 with the code below (its name mentions those
# removed filters); if it ever does again, only that exact code passes, and the sweep
# logs it as a gap between the server and the spec.
LIST_QUOTES_ARGS: dict[str, Any] = {"user_filter": "self"}
LIST_QUOTES_SPEC_GAP_CODE = (
    "Either_creator_user_id_or_rfq_creator_user_id_must_be_filled."
)

# Tool names of the argument dicts built inside the live sweep. The sweep asserts
# its dicts match these, so the offline drift test below sees the same names.
SIMULATION_PREVIEW_TOOLS = frozenset(
    {
        "create_order",
        "amend_order",
        "batch_create_orders",
        "decrease_order",
        "cancel_order",
        "batch_cancel_orders",
        "cancel_order_group",
    }
)
AUTH_REQUIRED_TOOLS = frozenset(
    {
        "get_balance",
        "get_total_resting_order_value",
        "get_positions",
        "get_fills",
        "get_settlements",
        "list_orders",
        "get_order",
        "get_order_queue_position",
        "list_order_groups",
        "get_order_queue_positions",
        "get_rfq_batch",
        "get_rfq_batch_best_quotes",
        "get_rfq_batch_quotes",
    }
)
PUBLIC_PARAM_TOOLS = frozenset(
    {
        "get_market",
        "get_event",
        "get_series",
        "get_market_orderbook",
        "get_market_candlesticks",
        "get_market_trades",
        "get_market_rules",
        "fetch_rules_pdf",
        "get_milestone",
        "get_event_live_data",
        "get_live_data_batch",
        "get_multivariate_collection",
        "get_historical_market",
        "get_historical_market_candlesticks",
        "batch_get_market_candlesticks",
    }
)

# Reads that find real sample data: source -> (tool, args, list key in the result).
DISCOVERY_READS: dict[str, tuple[str, dict[str, Any], str]] = {
    "milestone": ("get_milestones", {"limit": 1}, "milestones"),
    "order_group": ("list_order_groups", {}, "order_groups"),
    "rfq": ("list_rfqs", {}, "rfqs"),
    "structured_target": ("list_structured_targets", {}, "structured_targets"),
    "metro": ("get_concert_cancellation_availability", {}, "metros"),
    "transfer": ("list_intra_exchange_instance_transfers", {}, "transfers"),
}
# Spec 3.36.0 marks these lists required, so a result without one is malformed.
# order_groups and structured_targets are optional there and may be omitted.
REQUIRED_DISCOVERY_LISTS = frozenset({"milestones", "rfqs", "metros", "transfers"})

# Tools fed args from discovered data: tool -> (source, {arg: key in the item}).
# "market" and "event" come from list_events; "fixed" needs no discovery.
SAMPLE_ARG_SOURCES: dict[str, tuple[str, dict[str, str]]] = {
    "get_event_contract_exit_triggers": ("market", {"ticker": "ticker"}),
    "get_market_orderbooks": ("market", {"tickers": "ticker"}),
    "get_event_metadata": ("event", {"event_ticker": "event_ticker"}),
    "get_event_candlesticks": (
        "event",
        {"series_ticker": "series_ticker", "ticker": "event_ticker"},
    ),
    "get_live_data_by_milestone": ("milestone", {"milestone_id": "id"}),
    "get_game_stats": ("milestone", {"milestone_id": "id"}),
    "get_live_data": ("milestone", {"type": "type", "milestone_id": "id"}),
    "get_order_group": ("order_group", {"order_group_id": "id"}),
    "get_rfq": ("rfq", {"rfq_id": "id"}),
    "get_structured_target": ("structured_target", {"structured_target_id": "id"}),
    "list_concerts": ("metro", {"metro_id": "id"}),
    "get_intra_exchange_instance_transfer": (
        "transfer",
        {"transfer_id": "transfer_id"},
    ),
    "search_concerts": ("fixed", {}),
}
SAMPLE_ARG_TOOLS = frozenset(SAMPLE_ARG_SOURCES)
SAMPLE_ARG_EXTRAS: dict[str, dict[str, Any]] = {
    "get_event_candlesticks": {"period_interval": 60},
    "search_concerts": {"q": "live"},
}
# These take the sweep's one-hour candle window as start_ts and end_ts.
WINDOWED_SAMPLE_TOOLS = frozenset({"get_event_candlesticks"})
# 404 means Kalshi has no live data for that milestone, as for get_event_live_data.
SAMPLE_NOT_FOUND_OK = frozenset(
    {"get_live_data_by_milestone", "get_game_stats", "get_live_data"}
)

# Tools the sweep cannot feed real args: no discovery read returns their ids.
# get_event_forecast_percentile_history is here too: the spec has no field that
# says which events carry a forecast, and an event without one answers 400.
# Each is called with {} and must fail local validation naming exactly these
# fields, without sending a request.
SCHEMA_VALIDATED_REQUIRED: dict[str, frozenset[str]] = {
    "get_rfq_quote": frozenset({"rfq_id", "quote_id"}),
    "get_weather_index": frozenset({"city"}),
    "get_weather_index_calibrations": frozenset({"city"}),
    "get_fcm_subtrader_blocked_categories": frozenset({"subtrader_id"}),
    "get_event_forecast_percentile_history": frozenset(
        {
            "series_ticker",
            "ticker",
            "percentiles",
            "start_ts",
            "end_ts",
            "period_interval",
        }
    ),
}
REQUIRES_ARGS_SCHEMA_VALIDATED = frozenset(SCHEMA_VALIDATED_REQUIRED)

_VALIDATION_COUNT = re.compile(r"(\d+) validation errors? for \w+")
_MISSING_FIELD = re.compile(r"^[ \t]*(\S+)\n[ \t]+Field required \[type=missing", re.M)
_HTTP_STATUS = re.compile(r"Kalshi API \d{3}")
_ERROR_CODE = re.compile(r'"code":\s*"([^"]*)"')


def is_permission_denied(name: str, text: str) -> bool:
    """True only for an allowlisted tool whose error is a 403 permission_denied."""
    return (
        name in PERMISSION_DENIED_OK
        and text.startswith(f"Error in {name}:")
        and "403" in text
        and "permission_denied" in text
    )


def is_list_quotes_spec_gap(text: str) -> bool:
    """True only for a list_quotes 403 whose sole error code is the known gap code."""
    return (
        text.startswith("Error in list_quotes:")
        and "Kalshi API 403" in text
        and _ERROR_CODE.findall(text) == [LIST_QUOTES_SPEC_GAP_CODE]
    )


def is_required_args_error(name: str, text: str, fields: frozenset[str]) -> bool:
    """True when text is the local validation error naming exactly ``fields``."""
    if not text.startswith(f"Error in {name}:") or _HTTP_STATUS.search(text):
        return False
    if "Field required" not in text:
        return False
    count = _VALIDATION_COUNT.search(text)
    if count is None or int(count.group(1)) != len(fields):
        return False
    return frozenset(_MISSING_FIELD.findall(text)) == fields


def first_listed(tool: str, text: str, key: str) -> dict[str, Any] | None:
    """Return the first object in a discovery read's list, or None if there is none.

    An error result or an unexpected shape fails the test, including a list item
    that is not an object and a missing list the spec marks required. Only a
    well-formed empty list, or an omitted optional one, leads to a skip.
    """
    assert not text.startswith(f"Error in {tool}:"), f"{tool} failed: {text}"
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise AssertionError(f"{tool} returned non-JSON: {text!r}") from exc
    assert isinstance(data, dict), f"{tool} returned a non-object: {data!r}"
    items = data.get(key)
    if items is None:
        assert key not in REQUIRED_DISCOVERY_LISTS, f"{tool} omitted {key}: {data!r}"
        return None
    assert isinstance(items, list), f"{tool} has no {key} list: {data!r}"
    for item in items:
        assert isinstance(item, dict), f"{tool} listed a non-object: {item!r}"
    return items[0] if items else None


def sample_args_for(
    tool: str,
    found: dict[str, dict[str, Any] | None],
    window: tuple[int, int],
) -> dict[str, Any] | str:
    """Build a sample-arg tool's args from discovered data, or return a skip reason."""
    source, fields = SAMPLE_ARG_SOURCES[tool]
    item = {} if source == "fixed" else found.get(source)
    if item is None:
        return f"no usable {source} discovered"
    args: dict[str, Any] = {}
    for arg, key in fields.items():
        value = item.get(key)
        if not isinstance(value, str) or not value:
            return f"discovered {source} has no {key}"
        args[arg] = value
    if tool == "get_market_orderbooks":
        args["tickers"] = [args["tickers"]]
    if tool in WINDOWED_SAMPLE_TOOLS:
        args["start_ts"], args["end_ts"] = window
    args.update(SAMPLE_ARG_EXTRAS.get(tool, {}))
    return args


def sample_result_ok(name: str, text: str, has_credentials: bool) -> bool:
    """Judge a sample-arg tool's result. Only the listed outcomes pass."""
    if not text.startswith(f"Error in {name}:"):
        return True
    if not has_credentials and MISSING_CREDENTIALS_TEXT in text:
        return True
    return name in SAMPLE_NOT_FOUND_OK and "Kalshi API 404" in text


def is_usable_sample_market(market: dict[str, Any]) -> bool:
    """Return True for an open, single (non-multivariate) market with a ticker."""
    ticker = market.get("ticker")
    if not isinstance(ticker, str) or not ticker:
        return False
    if market.get("status") not in ACTIVE_MARKET_STATUSES:
        return False
    if ticker.startswith(MULTIVARIATE_TICKER_PREFIX):
        return False
    if market.get("mve_collection_ticker") or market.get("mve_selected_legs"):
        return False
    return True


def pick_sample_market(markets: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Return the first usable sample market, or None when there is none."""
    for market in markets:
        if is_usable_sample_market(market):
            return market
    return None


def require_sample_market(markets: list[dict[str, Any]]) -> dict[str, Any]:
    """Return the first usable sample market, or skip the test with a reason."""
    market = pick_sample_market(markets)
    if market is None:
        pytest.skip(
            "No open, non-multivariate Kalshi market found to use as the live sample"
        )
    return market


LIST_EVENTS_ARGS: dict[str, Any] = {
    "status": "open",
    "with_nested_markets": True,
    "limit": 100,
}


def extract_event_markets(text: str) -> list[dict[str, Any]]:
    """Parse a list_events result into its nested markets.

    An error result or an unexpected shape fails the test; only a
    well-formed result can lead to a skip.
    """
    assert not text.startswith("Error in list_events:"), f"list_events failed: {text}"
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise AssertionError(f"list_events returned non-JSON: {text!r}") from exc
    assert isinstance(data, dict), f"list_events returned a non-object: {data!r}"
    events = data.get("events")
    assert isinstance(events, list), f"list_events has no events list: {data!r}"
    markets: list[dict[str, Any]] = []
    for event in events:
        assert isinstance(event, dict), f"list_events event is not an object: {event!r}"
        nested = event.get("markets")
        if nested is None:
            nested = []
        assert isinstance(nested, list), f"event markets is not a list: {event!r}"
        markets.extend(m for m in nested if isinstance(m, dict))
    return markets


def extract_event_series(text: str) -> dict[str, str]:
    """Map each event_ticker in a list_events result to its series_ticker.

    Call it only after extract_event_markets accepted the same text.
    """
    series: dict[str, str] = {}
    for event in json.loads(text)["events"]:
        event_ticker = event.get("event_ticker")
        series_ticker = event.get("series_ticker")
        if isinstance(event_ticker, str) and isinstance(series_ticker, str):
            if event_ticker and series_ticker:
                series[event_ticker] = series_ticker
    return series


async def discover_sample_market() -> tuple[dict[str, Any], str | None]:
    """Find a live sample market and its event's series_ticker.

    Lookup failures fail; an empty result skips. The series is None when the
    market's event does not carry one.
    """
    content = await handle_call_tool("list_events", LIST_EVENTS_ARGS)
    assert content, "list_events returned no content"
    text = content[0].text
    market = require_sample_market(extract_event_markets(text))
    event_ticker = market.get("event_ticker")
    if not isinstance(event_ticker, str):
        return market, None
    return market, extract_event_series(text).get(event_ticker)


def test_pick_sample_market_skips_multivariate_and_closed() -> None:
    markets: list[dict[str, Any]] = [
        {"ticker": "KXMVECROSSCATEGORY-S1-A", "status": "active"},
        {"ticker": "KXFOO-1", "status": "active", "mve_collection_ticker": "KXC"},
        {"ticker": "KXBAR-1", "status": "active", "mve_selected_legs": [{"x": 1}]},
        {"ticker": "KXCLOSED-1", "status": "closed"},
        {"ticker": "KXSETTLED-1", "status": "settled"},
        {"status": "active"},
        {"ticker": "KXGOOD-1", "status": "active", "event_ticker": "KXGOOD"},
        {"ticker": "KXGOOD-2", "status": "open"},
    ]
    assert pick_sample_market(markets) == markets[6]
    assert pick_sample_market([{"ticker": "KXOPEN-1", "status": "open"}]) == {
        "ticker": "KXOPEN-1",
        "status": "open",
    }


def test_require_sample_market_skips_when_none_usable() -> None:
    assert pick_sample_market([]) is None
    with pytest.raises(pytest.skip.Exception, match="non-multivariate"):
        require_sample_market(
            [
                {"ticker": "KXMVEX-1", "status": "active"},
                {"ticker": "KXDONE-1", "status": "finalized"},
            ]
        )
    good = {"ticker": "KXGOOD-1", "status": "active"}
    assert require_sample_market([good]) is good


@pytest.mark.live
@pytest.mark.asyncio
async def test_all_discovered_kalshi_tools_live(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Dynamically discover and exercise 100% of registered Kalshi tools against sandbox or safety gates."""
    settings = get_settings()
    if settings.is_production and not settings.KALSHI_READONLY:
        pytest.fail(
            "A production live run needs KALSHI_READONLY=1. Refusing before any call."
        )
    tools = ToolRegistry.get_tools()
    assert len(tools) > 0, "No tools registered in ToolRegistry"
    has_credentials = settings.has_credentials

    # Count every request the client sends, so a schema-validated call can prove
    # it never reached Kalshi.
    sent_requests = [0]
    original_request = kalshi_client._request

    async def counting_request(*args: Any, **kwargs: Any) -> Any:
        sent_requests[0] += 1
        return await original_request(*args, **kwargs)

    monkeypatch.setattr(kalshi_client, "_request", counting_request)

    # Discover live sample entities for parameterized tools
    sample_ticker = "KXTEST"
    sample_event = "KXTEST"
    sample_series = "KXTEST"
    sample_milestone = "KXTEST"
    sample_collection = "KXTEST"

    # The first page of list_markets is mostly multivariate (KXMVE...) markets,
    # which can 404 on per-market endpoints, so walk open events instead.
    market, event_series = await discover_sample_market()
    sample_ticker = market["ticker"]
    sample_event = market.get("event_ticker") or sample_event

    try:
        s_res = await handle_call_tool("list_series", {})
        s_data = json.loads(s_res[0].text)
        series_list = s_data.get("series", [])
        for s in series_list:
            if s.get("contract_terms_url") and s.get("ticker"):
                sample_series = s["ticker"]
                break
    except Exception:
        pass

    # Discovery for the sample-arg tools. A failed read fails the tools that
    # depend on it; an empty one skips them. No id is invented.
    found: dict[str, dict[str, Any] | None] = {
        "market": market,
        "event": {
            "event_ticker": market.get("event_ticker"),
            "series_ticker": event_series,
        },
    }
    discovery_errors: dict[str, str] = {}
    for source, (read, read_args, key) in DISCOVERY_READS.items():
        d_res = await handle_call_tool(read, read_args)
        d_text = d_res[0].text if d_res else ""
        if not has_credentials and MISSING_CREDENTIALS_TEXT in d_text:
            found[source] = None
            continue
        try:
            found[source] = first_listed(read, d_text, key)
        except AssertionError as exc:
            discovery_errors[source] = str(exc)

    # The existing milestone tools keep their placeholder when none is found.
    milestone = found.get("milestone")
    if milestone and isinstance(milestone.get("id"), str) and milestone["id"]:
        sample_milestone = milestone["id"]

    # One hour of 60-minute candles. Both candlestick schemas require this window.
    candle_end = int(time.time())
    candle_start = candle_end - 3600
    sample_plans = {
        name: sample_args_for(name, found, (candle_start, candle_end))
        for name in SAMPLE_ARG_TOOLS
    }

    try:
        c_res = await handle_call_tool("list_multivariate_collections", {"limit": 1})
        c_data = json.loads(c_res[0].text)
        contracts = c_data.get("multivariate_contracts", [])
        if contracts and contracts[0].get("collection_ticker"):
            sample_collection = contracts[0]["collection_ticker"]
    except Exception:
        pass

    simulation_preview_tools: dict[str, dict[str, Any]] = {
        "create_order": {
            "ticker": sample_ticker,
            "action": "buy",
            "side": "yes",
            "count": 1,
            "limit_price": 50,
            "confirm": False,
        },
        "amend_order": {
            "order_id": "00000000-0000-0000-0000-000000000000",
            "ticker": sample_ticker,
            "action": "buy",
            "side": "yes",
            "count": 1,
            "limit_price": 50,
            "confirm": False,
        },
        "batch_create_orders": {
            "orders": [
                {
                    "ticker": sample_ticker,
                    "action": "buy",
                    "side": "yes",
                    "count": 1,
                    "limit_price": 50,
                }
            ],
            "confirm": False,
        },
        "decrease_order": {
            "order_id": "00000000-0000-0000-0000-000000000000",
            "reduce_by": 1,
            "confirm": False,
        },
        "cancel_order": {
            "order_id": "00000000-0000-0000-0000-000000000000",
            "confirm": False,
        },
        "batch_cancel_orders": {
            "order_ids": ["00000000-0000-0000-0000-000000000000"],
            "confirm": False,
        },
        "cancel_order_group": {
            "order_group_id": "00000000-0000-0000-0000-000000000000",
            "confirm": False,
        },
    }

    auth_required_tools: dict[str, dict[str, Any]] = {
        "get_balance": {},
        "get_total_resting_order_value": {},
        "get_positions": {},
        "get_fills": {},
        "get_settlements": {},
        "list_orders": {},
        "get_order": {"order_id": "00000000-0000-0000-0000-000000000000"},
        "get_order_queue_position": {
            "order_id": "00000000-0000-0000-0000-000000000000",
        },
        "list_order_groups": {},
        # Production returns 400 when neither filter is set. Pass one.
        "get_order_queue_positions": {"market_tickers": sample_ticker},
        # A well-formed id. 400/404 are accepted on the authenticated branch.
        # 404 on best quotes is expected until Kalshi enables RFQ batches.
        "get_rfq_batch": {
            "rfq_batch_id": "00000000-0000-0000-0000-000000000000",
        },
        "get_rfq_batch_best_quotes": {
            "rfq_batch_id": "00000000-0000-0000-0000-000000000000",
        },
        "get_rfq_batch_quotes": {
            "rfq_batch_id": "00000000-0000-0000-0000-000000000000",
        },
    }

    public_param_tools: dict[str, dict[str, Any]] = {
        "get_market": {"ticker": sample_ticker},
        "get_event": {"event_ticker": sample_event},
        "get_series": {"series_ticker": sample_series},
        "get_market_orderbook": {"ticker": sample_ticker},
        "get_market_candlesticks": {"ticker": sample_ticker},
        "get_market_trades": {"ticker": sample_ticker},
        "get_market_rules": {"ticker": sample_ticker},
        "fetch_rules_pdf": {"series_ticker": sample_series},
        "get_milestone": {"milestone_id": sample_milestone},
        "get_event_live_data": {"event_ticker": sample_event},
        "get_live_data_batch": {"milestone_ids": [sample_milestone]},
        "get_multivariate_collection": {"collection_ticker": sample_collection},
        "get_historical_market": {"ticker": sample_ticker},
        "get_historical_market_candlesticks": {
            "ticker": sample_ticker,
            "start_ts": candle_start,
            "end_ts": candle_end,
            "period_interval": 60,
        },
        "batch_get_market_candlesticks": {
            "market_tickers": sample_ticker,
            "start_ts": candle_start,
            "end_ts": candle_end,
            "period_interval": 60,
        },
    }

    assert frozenset(simulation_preview_tools) == SIMULATION_PREVIEW_TOOLS
    assert frozenset(auth_required_tools) == AUTH_REQUIRED_TOOLS
    assert frozenset(public_param_tools) == PUBLIC_PARAM_TOOLS

    # Neither filter is refused locally (production answers 400). The read with
    # market_tickers runs in the loop below.
    empty = await handle_call_tool("get_order_queue_positions", {})
    assert "Provide market_tickers or event_ticker." in empty[0].text

    results: list[dict[str, Any]] = []

    for tool in tools:
        t0 = time.perf_counter()
        name = tool.name

        if name in SAMPLE_ARG_TOOLS:
            source = SAMPLE_ARG_SOURCES[name][0]
            plan = sample_plans[name]
            if source in discovery_errors:
                results.append(
                    {
                        "tool": name,
                        "status": "FAIL",
                        "latency_ms": 0.0,
                        "error": f"discovery failed: {discovery_errors[source]}",
                    }
                )
                continue
            if isinstance(plan, str):
                results.append(
                    {"tool": name, "status": f"SKIP ({plan})", "latency_ms": 0.0}
                )
                continue

        if name in simulation_preview_tools:
            args = simulation_preview_tools[name]
        elif name in auth_required_tools:
            args = auth_required_tools[name]
        elif name in public_param_tools:
            args = public_param_tools[name]
        elif name in SAMPLE_ARG_TOOLS:
            args = plan
        elif name == "list_quotes":
            args = LIST_QUOTES_ARGS
        else:
            args = {}

        try:
            sent_before = sent_requests[0]
            content = await handle_call_tool(name, args)
            dur = (time.perf_counter() - t0) * 1000
            sent = sent_requests[0] - sent_before
            text = content[0].text if content else ""

            if name in simulation_preview_tools:
                assert "preview" in text.lower() or "simulation" in text.lower()
                status = "PASS (Simulation Preview Verified)"
            elif name in auth_required_tools:
                if has_credentials:
                    # The FCM-only endpoint returns 403 to regular member accounts.
                    # The filtered queue-positions read must succeed: a 400 there
                    # means the market_tickers filter was not accepted.
                    failed = text.startswith(f"Error in {name}:")
                    if name == "get_order_queue_positions":
                        assert not failed, text
                    assert (
                        not failed
                        or "400" in text
                        or "404" in text
                        or is_permission_denied(name, text)
                    )
                    status = "PASS (Authenticated Payload Verified)"
                else:
                    assert "needs a Kalshi API key" in text
                    status = "PASS (Auth Safety Gate Enforced)"
            elif name in REQUIRES_ARGS_SCHEMA_VALIDATED:
                assert sent == 0, f"{name} sent {sent} request(s): {text}"
                fields = SCHEMA_VALIDATED_REQUIRED[name]
                assert is_required_args_error(name, text, fields), text
                status = "PASS (Required Args Schema-Validated)"
            elif name == "list_quotes":
                failed = text.startswith("Error in list_quotes:")
                assert not failed or is_list_quotes_spec_gap(text), text
                if failed:
                    print(
                        "list_quotes: server-versus-spec gap, 403 "
                        f"{LIST_QUOTES_SPEC_GAP_CODE} with user_filter=self"
                    )
                status = (
                    "PASS (403 Server-vs-Spec Gap Logged)"
                    if failed
                    else "PASS (Live Payload OK)"
                )
            elif name in PERMISSION_DENIED_OK:
                failed = text.startswith(f"Error in {name}:")
                assert not failed or is_permission_denied(name, text), text
                status = (
                    "PASS (403 permission_denied Allowlisted)"
                    if failed
                    else "PASS (Live Payload OK)"
                )
            elif name in SAMPLE_ARG_TOOLS:
                assert sample_result_ok(name, text, has_credentials), text
                status = "PASS (Discovered Sample Args)"
            elif name in {
                "get_historical_market",
                "get_historical_market_candlesticks",
            }:
                # 404 is acceptable only when the sample market is not in the
                # historical tier.
                assert not text.startswith(f"Error in {name}:") or "404" in text
                status = "PASS (Historical Market Endpoint Checked)"
            elif name in {"get_event_live_data", "get_live_data_batch"}:
                # 404 means Kalshi has no live data for that event or milestone.
                assert not text.startswith(f"Error in {name}:") or "404" in text
                status = "PASS (Live Scoreboard Endpoint Checked)"
            else:
                err_msg = f"Tool {name} returned error: {text}"
                assert not text.startswith(f"Error in {name}:"), err_msg
                status = "PASS (Live Payload OK)"

            results.append({"tool": name, "status": status, "latency_ms": dur})
        except Exception as exc:
            dur = (time.perf_counter() - t0) * 1000
            results.append(
                {"tool": name, "status": "FAIL", "latency_ms": dur, "error": str(exc)}
            )

    failed = [r for r in results if r["status"] == "FAIL"]
    assert not failed, f"Live tool verification failed for: {failed}"
    assert len(results) == len(tools)
    skipped = [r["tool"] for r in results if r["status"].startswith("SKIP")]
    if skipped:
        print(f"Sample-arg tools skipped (no discovered data): {sorted(skipped)}")

    # Separate verification for expected not-found handling with placeholder identifier
    nf_content = await handle_call_tool(
        "get_market", {"ticker": "NON_EXISTENT_PLACEHOLDER_MARKET_99999"}
    )
    assert len(nf_content) > 0
    assert nf_content[0].text.startswith("Error in get_market:")
    assert "404" in nf_content[0].text or "not found" in nf_content[0].text.lower()


@pytest.mark.parametrize(
    "text",
    [
        "Error in list_events: 401 Unauthorized",
        "not json",
        "[]",
        '{"cursor": ""}',
        '{"events": {}}',
        '{"events": ["KXFOO"]}',
        '{"events": [{"markets": {}}]}',
    ],
)
def test_extract_event_markets_fails_on_bad_result(text: str) -> None:
    with pytest.raises(AssertionError):
        extract_event_markets(text)


def test_extract_event_markets_flattens_nested_markets() -> None:
    text = json.dumps(
        {
            "events": [
                {"markets": [{"ticker": "KXA-1"}, "junk"]},
                {"markets": None},
                {},
                {"markets": [{"ticker": "KXB-1"}]},
            ]
        }
    )
    assert extract_event_markets(text) == [{"ticker": "KXA-1"}, {"ticker": "KXB-1"}]


class _FakeContent:
    def __init__(self, text: str) -> None:
        self.text = text


@pytest.mark.asyncio
async def test_discover_sample_market_fails_on_lookup_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def boom(name: str, args: dict[str, Any]) -> list[_FakeContent]:
        raise RuntimeError("network down")

    async def error_result(name: str, args: dict[str, Any]) -> list[_FakeContent]:
        return [_FakeContent("Error in list_events: 401 Unauthorized")]

    async def empty_content(name: str, args: dict[str, Any]) -> list[_FakeContent]:
        return []

    async def bad_shape(name: str, args: dict[str, Any]) -> list[_FakeContent]:
        return [_FakeContent('{"unexpected": true}')]

    cases = (
        (boom, RuntimeError),
        (error_result, AssertionError),
        (empty_content, AssertionError),
        (bad_shape, AssertionError),
    )
    for fake, expected in cases:
        monkeypatch.setattr(sys.modules[__name__], "handle_call_tool", fake)
        try:
            with pytest.raises(expected):
                await discover_sample_market()
        except pytest.skip.Exception:
            pytest.fail(f"{fake.__name__}: lookup failure skipped instead of failing")


@pytest.mark.asyncio
async def test_discover_sample_market_skips_or_picks_on_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []
    payload: dict[str, Any] = {
        "events": [{"markets": [{"ticker": "KXMVEX-1", "status": "active"}]}]
    }

    async def fake(name: str, args: dict[str, Any]) -> list[_FakeContent]:
        calls.append((name, args))
        return [_FakeContent(json.dumps(payload))]

    monkeypatch.setattr(sys.modules[__name__], "handle_call_tool", fake)
    with pytest.raises(pytest.skip.Exception, match="non-multivariate"):
        await discover_sample_market()
    assert calls == [("list_events", LIST_EVENTS_ARGS)]

    good = {"ticker": "KXGOOD-1", "status": "active", "event_ticker": "KXGOOD"}
    payload["events"].append({"markets": [good]})
    assert await discover_sample_market() == (good, None)

    payload["events"][-1].update({"event_ticker": "KXGOOD", "series_ticker": "KXS"})
    assert await discover_sample_market() == (good, "KXS")


def test_extract_event_series_maps_events_that_carry_a_series() -> None:
    text = json.dumps(
        {
            "events": [
                {"event_ticker": "KXA", "series_ticker": "KXSA"},
                {"event_ticker": "KXB", "series_ticker": ""},
                {"event_ticker": "KXC"},
                {"series_ticker": "KXSD"},
            ]
        }
    )
    assert extract_event_series(text) == {"KXA": "KXSA"}


def _registered() -> dict[str, Any]:
    return {name: tool for name, (tool, _) in ToolRegistry._tools.items()}


def test_schema_validated_set_is_every_required_tool_the_sweep_cannot_feed() -> None:
    registered = _registered()
    required = {
        name for name, tool in registered.items() if tool.input_schema.get("required")
    }
    fed = (
        SIMULATION_PREVIEW_TOOLS
        | AUTH_REQUIRED_TOOLS
        | PUBLIC_PARAM_TOOLS
        | SAMPLE_ARG_TOOLS
    )
    assert fed <= set(registered)
    assert REQUIRES_ARGS_SCHEMA_VALIDATED == required - fed
    for name, fields in SCHEMA_VALIDATED_REQUIRED.items():
        assert set(registered[name].input_schema["required"]) == fields, name


def test_live_sweep_lists_hold_only_registered_read_tools() -> None:
    registered = _registered()
    assert PERMISSION_DENIED_OK <= set(registered)
    reads = PERMISSION_DENIED_OK | SAMPLE_ARG_TOOLS | REQUIRES_ARGS_SCHEMA_VALIDATED
    reads |= {"list_quotes"}
    reads |= {read for read, _, _ in DISCOVERY_READS.values()}
    for name in reads:
        assert name in registered, name
        assert registered[name].annotations.read_only_hint is True, name
    fed_or_validated = SAMPLE_ARG_TOOLS | REQUIRES_ARGS_SCHEMA_VALIDATED
    assert not PERMISSION_DENIED_OK & fed_or_validated
    assert not SAMPLE_ARG_TOOLS & REQUIRES_ARGS_SCHEMA_VALIDATED
    assert set(SAMPLE_ARG_EXTRAS) <= SAMPLE_ARG_TOOLS
    assert WINDOWED_SAMPLE_TOOLS | SAMPLE_NOT_FOUND_OK <= SAMPLE_ARG_TOOLS


def test_is_permission_denied_needs_allowlist_403_and_code() -> None:
    denied = (
        'Error in get_fcm_fills: Kalshi API 403 on GET /fcm/fills: {"error": '
        '{"code": "permission_denied"}}'
    )
    assert is_permission_denied("get_fcm_fills", denied)
    held = (
        "Error in list_quotes: Kalshi API 403 on GET /communications/quotes: "
        '{"error": {"code": "Either_creator_user_id_or_rfq_creator_user_id_must_be'
        '_filled."}}'
    )
    assert not is_permission_denied("list_quotes", held)
    assert "list_quotes" not in PERMISSION_DENIED_OK
    other = denied.replace("get_fcm_fills", "get_balance")
    assert not is_permission_denied("get_balance", other)
    assert not is_permission_denied(
        "get_fcm_fills", denied.replace("permission_denied", "forbidden")
    )
    assert not is_permission_denied("get_fcm_fills", denied.replace("403", "401"))
    assert not is_permission_denied("get_fcm_fills", '{"fills": []}')


_MISSING_LINE = "    Field required [type=missing, input_value={}, input_type=dict]"


def _missing(model: str, fields: list[str]) -> str:
    noun = "error" if len(fields) == 1 else "errors"
    lines = [f"{len(fields)} validation {noun} for {model}"]
    for field in fields:
        lines.append(f"  {field}")
        lines.append(_MISSING_LINE)
    return "\n".join(lines)


def test_is_required_args_error_needs_exactly_the_missing_fields() -> None:
    both = frozenset({"rfq_id", "quote_id"})
    text = "Error in get_rfq_quote: " + _missing("M", ["rfq_id", "quote_id"])
    assert is_required_args_error("get_rfq_quote", text, both)
    assert not is_required_args_error("get_rfq_quote", text, frozenset({"rfq_id"}))
    one = "Error in get_rfq_quote: " + _missing("M", ["rfq_id"])
    assert not is_required_args_error("get_rfq_quote", one, both)
    assert not is_required_args_error("get_rfq", text, both)
    prefix = "Error in get_rfq_quote: Kalshi API 400 on GET /x: "
    http = prefix + _missing("M", ["rfq_id", "quote_id"])
    assert not is_required_args_error("get_rfq_quote", http, both)
    assert not is_required_args_error("get_rfq_quote", "Error in get_rfq_quote:", both)


@pytest.mark.asyncio
async def test_schema_validated_tools_fail_locally_without_a_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[str] = []

    async def no_request(method: str, path: str, *args: Any, **kwargs: Any) -> Any:
        sent.append(path)
        raise AssertionError(f"unexpected request {method} {path}")

    monkeypatch.setattr(kalshi_client, "_request", no_request)
    for name, fields in SCHEMA_VALIDATED_REQUIRED.items():
        content = await handle_call_tool(name, {})
        assert is_required_args_error(name, content[0].text, fields), content
    assert sent == []


def _full_discovery() -> dict[str, dict[str, Any] | None]:
    return {
        "market": {"ticker": "KXGOOD-1", "event_ticker": "KXGOOD"},
        "event": {"event_ticker": "KXGOOD", "series_ticker": "KXS"},
        "milestone": {"id": "m-1", "type": "football_game"},
        "order_group": {"id": "og-1"},
        "rfq": {"id": "rfq-1"},
        "structured_target": {"id": "st-1"},
        "metro": {"id": "jambase:1"},
        "transfer": {"transfer_id": "t-1"},
    }


def test_sample_args_for_uses_discovered_data_or_names_the_gap() -> None:
    window = (1000, 4600)
    found = _full_discovery()
    assert sample_args_for("get_market_orderbooks", found, window) == {
        "tickers": ["KXGOOD-1"]
    }
    assert sample_args_for("get_event_candlesticks", found, window) == {
        "series_ticker": "KXS",
        "ticker": "KXGOOD",
        "start_ts": 1000,
        "end_ts": 4600,
        "period_interval": 60,
    }
    assert sample_args_for("get_live_data", found, window) == {
        "type": "football_game",
        "milestone_id": "m-1",
    }
    assert sample_args_for("search_concerts", {}, window) == {"q": "live"}

    found["order_group"] = None
    reason = sample_args_for("get_order_group", found, window)
    assert reason == "no usable order_group discovered"
    found["event"] = {"event_ticker": "KXGOOD", "series_ticker": None}
    assert sample_args_for("get_event_metadata", found, window) == {
        "event_ticker": "KXGOOD"
    }
    reason = sample_args_for("get_event_candlesticks", found, window)
    assert reason == "discovered event has no series_ticker"
    found["milestone"] = {"id": "m-1"}
    assert sample_args_for("get_game_stats", found, window) == {"milestone_id": "m-1"}
    reason = sample_args_for("get_live_data", found, window)
    assert reason == "discovered milestone has no type"


@pytest.mark.asyncio
async def test_sample_args_pass_local_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[str] = []

    async def fake_request(method: str, path: str, *args: Any, **kwargs: Any) -> Any:
        sent.append(f"{method} {path}")
        return {}

    monkeypatch.setattr(kalshi_client, "_request", fake_request)
    registered = _registered()
    found = _full_discovery()
    for name in sorted(SAMPLE_ARG_TOOLS):
        args = sample_args_for(name, found, (1000, 4600))
        assert isinstance(args, dict), (name, args)
        required = set(registered[name].input_schema.get("required", []))
        assert required <= set(args), name
        text = (await handle_call_tool(name, args))[0].text
        failed = text.startswith(f"Error in {name}:")
        assert not failed or MISSING_CREDENTIALS_TEXT in text, (name, text)
    assert all(entry.startswith("GET ") for entry in sent), sent


def test_first_listed_fails_on_bad_results_and_skips_when_empty() -> None:
    for text in (
        "Error in list_rfqs: Kalshi API 500 on GET /communications/rfqs",
        "not json",
        "[]",
        '{"rfqs": {}}',
        '{"rfqs": ["x", {"id": "r"}]}',
        '{"cursor": ""}',
    ):
        with pytest.raises(AssertionError):
            first_listed("list_rfqs", text, "rfqs")
    assert first_listed("list_rfqs", '{"rfqs": []}', "rfqs") is None
    two = '{"rfqs": [{"id": "r"}, {"id": "s"}]}'
    assert first_listed("list_rfqs", two, "rfqs") == {"id": "r"}
    text = '{"cursor": ""}'
    assert first_listed("list_order_groups", text, "order_groups") is None
    keys = {key for _, _, key in DISCOVERY_READS.values()}
    assert set(REQUIRED_DISCOVERY_LISTS) < keys


def test_sample_result_ok_allows_only_listed_outcomes() -> None:
    assert sample_result_ok("get_rfq", '{"rfq": {}}', True)
    assert not sample_result_ok("get_rfq", "Error in get_rfq: Kalshi API 404", True)
    assert sample_result_ok(
        "get_game_stats", "Error in get_game_stats: Kalshi API 404 on GET /x", True
    )
    assert not sample_result_ok(
        "get_game_stats", "Error in get_game_stats: Kalshi API 403 on GET /x", True
    )
    assert not sample_result_ok(
        "get_game_stats", "Error in get_game_stats: Kalshi API 500 on GET /404", True
    )
    gated = "Error in get_rfq: This action needs a Kalshi API key. Set it."
    assert sample_result_ok("get_rfq", gated, False)
    assert not sample_result_ok("get_rfq", gated, True)


def test_list_quotes_uses_spec_self_filter() -> None:
    schema = _registered()["list_quotes"].input_schema
    assert not schema.get("required")
    assert "user_filter" in schema["properties"]
    assert "rfq_user_filter" in schema["properties"]
    assert "quote_creator_user_id" not in schema["properties"]
    assert "rfq_creator_user_id" not in schema["properties"]
    assert LIST_QUOTES_ARGS == {"user_filter": "self"}


def test_list_quotes_spec_gap_accepts_only_that_code() -> None:
    gap = (
        "Error in list_quotes: Kalshi API 403 on GET /communications/quotes: "
        '{"error": {"code": "Either_creator_user_id_or_rfq_creator_user_id_must_be'
        '_filled."}}'
    )
    assert is_list_quotes_spec_gap(gap)
    assert not is_list_quotes_spec_gap(gap.replace("403", "400"))
    assert not is_list_quotes_spec_gap(gap.replace("Either_", "Other_"))
    assert not is_list_quotes_spec_gap(gap.replace("list_quotes", "list_rfqs"))
    denied = gap.replace(LIST_QUOTES_SPEC_GAP_CODE, "permission_denied")
    assert not is_list_quotes_spec_gap(denied)
    extra = gap[:-2] + ', "detail": {"code": "permission_denied"}}}'
    assert not is_list_quotes_spec_gap(extra)
    assert not is_list_quotes_spec_gap('{"quotes": []}')
