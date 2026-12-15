import argparse
import asyncio
import importlib.util
import inspect
import json
import logging
import signal
import sys
import time
import uuid
from collections.abc import AsyncIterator, Callable, Coroutine, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from functools import wraps
from typing import Any, Literal, cast

import mcp.server.stdio as mcp_server_stdio
import mcp.types as types
from fastmcp import FastMCP
from fastmcp.server.transforms.search import BM25SearchTransform, RegexSearchTransform
from fastmcp.tools.base import Tool, ToolResult
from fastmcp.tools.function_tool import FunctionTool
from mcp.server.lowlevel import NotificationOptions
from mcp.server.models import InitializationOptions

from mcp_server_kalshi import __version__
from mcp_server_kalshi.auth import (
    ALLOW_UNAUTHENTICATED_BIND_ENV,
    AUTH_TOKEN_ENV,
    SharedTokenVerifier,
    allow_unauthenticated_bind,
    is_localhost,
    read_auth_token,
)
from mcp_server_kalshi.config import get_settings
from mcp_server_kalshi.errors import KalshiAPIError, redact_message
from mcp_server_kalshi.kalshi_client import KalshiAPIClient
from mcp_server_kalshi.kalshi_client.client import (
    build_amend_order_payload,
    build_create_order_payload,
    build_decrease_order_payload,
    series_ticker_from_market,
)
from mcp_server_kalshi.kalshi_client.pdf import fetch_pdf_text
from mcp_server_kalshi.kalshi_client.schemas import (
    AmendOrderRequest,
    BatchCancelOrdersRequest,
    BatchCreateOrdersRequest,
    BatchGetMarketCandlesticksRequest,
    CancelOrderGroupRequest,
    CancelOrderRequest,
    CreateOrderRequest,
    DecreaseOrderRequest,
    EmptyRequest,
    FetchRulesPdfRequest,
    GetAccountApiUsageLevelVolumeProgressRequest,
    GetAccountEndpointCostsRequest,
    GetAccountLimitsRequest,
    GetBalanceRequest,
    GetCommunicationsIdRequest,
    GetConcertCancellationAvailabilityRequest,
    GetCreditHistoryRequest,
    GetDlpProgramsRequest,
    GetEventCandlesticksRequest,
    GetEventContractExitTriggersRequest,
    GetEventFeeChangesRequest,
    GetEventForecastPercentileHistoryRequest,
    GetEventLiveDataRequest,
    GetEventMetadataRequest,
    GetEventRequest,
    GetExchangeUserDataTimestampRequest,
    GetFCMEventContractDailyCapRequest,
    GetFCMFillsRequest,
    GetFCMOrdersRequest,
    GetFCMPositionsRequest,
    GetFCMSubtraderBlockedCategoriesRequest,
    GetFillsRequest,
    GetGameStatsRequest,
    GetHistoricalCutoffRequest,
    GetHistoricalFillsRequest,
    GetHistoricalMarketCandlesticksRequest,
    GetHistoricalMarketRequest,
    GetHistoricalPositionsRequest,
    GetHistoricalTradesRequest,
    GetIncentiveSchedulesRequest,
    GetIntraExchangeInstanceTransferRequest,
    GetLiveDataBatchRequest,
    GetLiveDataByMilestoneRequest,
    GetLiveDataRequest,
    GetMarketCandlesticksRequest,
    GetMarketOrderbookRequest,
    GetMarketOrderbooksRequest,
    GetMarketRequest,
    GetMarketRulesRequest,
    GetMarketTradesRequest,
    GetMilestoneRequest,
    GetMilestonesRequest,
    GetMultivariateCollectionRequest,
    GetOrderGroupMultipliersRequest,
    GetOrderGroupRequest,
    GetOrderQueuePositionRequest,
    GetOrderQueuePositionsRequest,
    GetOrderRequest,
    GetPositionsRequest,
    GetQuoteStatsRequest,
    GetRFQBatchBestQuotesRequest,
    GetRFQBatchQuotesRequest,
    GetRFQBatchRequest,
    GetRFQQuoteRequest,
    GetRFQRequest,
    GetSeriesFeeChangesRequest,
    GetSeriesRequest,
    GetSettlementsRequest,
    GetSportsFiltersRequest,
    GetStructuredTargetRequest,
    GetSubaccountBalancesRequest,
    GetSubaccountNettingRequest,
    GetTagsByCategoriesRequest,
    GetTargetBalanceAllocationRequest,
    GetTotalRestingOrderValueRequest,
    GetWeatherIndexCalibrationsRequest,
    GetWeatherIndexRequest,
    GetWeatherPointAvailabilityRequest,
    ListApiKeysRequest,
    ListBlockTradeProposalsRequest,
    ListConcertsRequest,
    ListDepositsRequest,
    ListEventsRequest,
    ListFCMSubtradersRequest,
    ListHistoricalMarketsRequest,
    ListHistoricalOrdersRequest,
    ListIncentiveProgramsRequest,
    ListIntraExchangeInstanceTransfersRequest,
    ListMarketsRequest,
    ListMultivariateCollectionsRequest,
    ListMultivariateEventsRequest,
    ListOrderGroupsRequest,
    ListOrdersRequest,
    ListQuotesRequest,
    ListRFQBatchesRequest,
    ListRFQsRequest,
    ListSeriesRequest,
    ListStructuredTargetsRequest,
    ListSubaccountTransfersRequest,
    ListWithdrawalsRequest,
    MCPSchemaBaseModel,
    SearchConcertsRequest,
)
from mcp_server_kalshi.profiles import (
    PROFILES,
    ReadOnlyAnnotations,
    ReadOnlyToolFilter,
    get_profile,
    is_read_only_tool,
    validate_allowlist,
)
from mcp_server_kalshi.ssrf import validate_pdf_url


def _background_info(env_label: str, is_production: bool) -> str:
    """Server MCP `instructions`, with the *resolved* environment stated as fact.

    The environment line is dynamic on purpose: a static "demo unless configured for prod"
    string leaves the model to guess which one is active, and it tends to assume demo. Stating
    the real environment here (instructions are always in context) is the primary signal.
    """
    env_line = (
        f"⚠️ ENVIRONMENT: this server is configured for {env_label}. Orders you place are REAL "
        "and settle for real money — confirm intent before trading."
        if is_production
        else f"ENVIRONMENT: this server is configured for {env_label}. Orders are simulated; "
        "no real money is at stake."
    )
    return f"""\
Kalshi is a regulated prediction-market exchange. You trade $1 binary contracts that settle
to YES ($1) or NO ($0) based on a real-world outcome.

{env_line}

Hierarchy:
- Series: a recurring template (e.g. 'KXELONMARS') that owns the legal contract terms,
  settlement sources, and the rules PDFs (contract_terms_url / contract_url).
- Event: a specific occurrence to bet on (e.g. 'KXELONMARS-99').
- Market: a single YES/NO question under an event, identified by a ticker.

Prices are quoted in whole cents (1-99). Buying YES at Pc costs P cents and pays $1 if YES.
Buying NO at Qc costs Q cents and pays $1 if NO; note YES + NO ~= 100c.

Workflow for deep trading:
1. Discover with list_markets / list_events / list_series (there is no free-text search).
2. Research with get_market, get_market_orderbook, get_market_candlesticks, get_market_trades.
3. Understand settlement with get_market_rules, and read the actual contract with fetch_rules_pdf.
4. Trade with create_order, amend_order, decrease_order, cancel_order,
   batch_create_orders, batch_cancel_orders, and cancel_order_group. Each requires confirm=true.

Call get_environment to re-confirm the active environment at any time. Order tools return a
preview and place or cancel nothing unless called with confirm=true.
"""


settings = get_settings()

KALSHI_BACKGROUND_INFO = _background_info(settings.env_label, settings.is_production)

_private_key_path, _private_key_pem = settings.client_private_key()
kalshi_client = KalshiAPIClient(
    base_url=settings.rest_base_url,
    api_key=settings.api_key_value(),
    private_key_path=_private_key_path,
    private_key_pem=_private_key_pem,
)


@asynccontextmanager
async def server_lifespan(server: FastMCP) -> AsyncIterator[dict[str, Any]]:
    """Manage server lifecycle and persistent client resources."""
    logging.getLogger(__name__).info("Starting up Kalshi MCP server")
    try:
        yield {"client": kalshi_client}
    finally:
        logging.getLogger(__name__).info("Shutting down Kalshi MCP resources")
        if kalshi_client is not None:
            await kalshi_client.aclose()


ToolSearchBackend = Literal["regex", "bm25"]

# Synthetic discovery tools. search_tools / search / get_schema are also annotated
# read-only. call_tool and execute are not: a write they reach is refused by
# ToolRegistry.get_handler. KALSHI_READONLY still lists them so the client can
# invoke read-only tools. None of these names is a catalog tool.
_READONLY_LISTED_SYNTHETIC = frozenset(
    {"search_tools", "call_tool", "search", "get_schema", "execute"}
)
TOOL_SEARCH_READ_ONLY_TOOLS = ("search_tools",)
CODE_MODE_READ_ONLY_TOOLS = ("search", "get_schema")

logger = logging.getLogger(__name__)


def _is_read_only(ann: Any) -> bool:
    if ann is None:
        return False
    val = getattr(ann, "read_only_hint", None)
    if val is not None:
        return bool(val)
    return bool(getattr(ann, "readOnlyHint", False))


# Largest HTTP request body, in bytes, that the streamable HTTP transport accepts. A
# larger body is rejected with HTTP 413 before any session or tool code runs, so a tool
# that takes a big input must fit under it. Raise this one value if a tool needs more;
# ``http_app(max_request_body_size=...)`` still overrides it per call. It is read at
# call time. Needs FastMCP >= 4.2.7 (the first release whose ``http_app()`` accepts
# ``max_request_body_size``).
MAX_REQUEST_BODY_SIZE = 4 * 1024 * 1024

_HTTP_APP_SIGNATURE = inspect.signature(FastMCP.http_app)


class KalshiFastMCP(FastMCP):
    _custom_version: str | None = None
    server: Any = None

    @property
    def version(self) -> str | None:
        return (
            self._custom_version
            if self._custom_version is not None
            else super().version
        )

    @version.setter
    def version(self, val: str) -> None:
        self._custom_version = val

    def get_capabilities(
        self,
        notification_options: NotificationOptions | None = None,
        experimental_capabilities: dict[str, Any] | None = None,
    ) -> types.ServerCapabilities:
        return self._mcp_server.get_capabilities(
            notification_options=notification_options or NotificationOptions(),
            experimental_capabilities=experimental_capabilities or {},
        )

    async def list_tools(self, *args: Any, **kwargs: Any) -> Sequence[Tool]:
        tools = await super().list_tools(*args, **kwargs)
        if not settings.KALSHI_READONLY:
            return tools
        names = {tool.name for tool in tools}
        # A discovery transform's client-facing list is only the synthetic tools.
        # Keep those (call_tool and execute have no readOnlyHint) and drop anything
        # else. The re-entrant catalog read is the real tool list: leave it intact
        # so call_tool and execute can reach ToolRegistry.get_handler. search_tools
        # drops writes itself.
        discovery = _discovery_attached(self)
        if discovery and names and not names <= _READONLY_LISTED_SYNTHETIC:
            return list(tools)
        return [
            tool
            for tool in tools
            if _is_read_only(tool.annotations)
            or tool.name in _READONLY_LISTED_SYNTHETIC
        ]

    def add_request_handler(self, *args: Any, **kwargs: Any) -> Any:
        return self._mcp_server.add_request_handler(*args, **kwargs)

    async def run(self, *args: Any, **kwargs: Any) -> Any:  # type: ignore[override]
        if args and len(args) >= 2:
            return await self._mcp_server.run(*args, **kwargs)
        return await self.run_stdio_async(show_banner=False)

    def http_app(self, *args: Any, **kwargs: Any) -> Any:
        """``FastMCP.http_app`` with the house request-body cap filled in.

        ``max_request_body_size`` missing or ``None`` becomes ``MAX_REQUEST_BODY_SIZE``
        (FastMCP's own ``None`` would mean the SDK default, so ``None`` here means "use
        the house default"). An explicit integer, positional or keyword, wins. Every
        other argument passes through unchanged. ``streamable_http_app`` and so
        ``run_streamable_http`` (the app uvicorn serves) build through this method.
        """
        bound = _HTTP_APP_SIGNATURE.bind(self, *args, **kwargs)
        if bound.arguments.get("max_request_body_size") is None:
            bound.arguments["max_request_body_size"] = MAX_REQUEST_BODY_SIZE
        return FastMCP.http_app(*bound.args, **bound.kwargs)

    def streamable_http_app(
        self,
        path: str | None = None,
        stateless_http: bool | None = None,
        json_response: bool | None = None,
        host: str = "127.0.0.1",
        port: int = 8000,
        **kwargs: Any,
    ) -> Any:
        """Compatibility bridge for streamable HTTP ASGI application."""
        allowed_hosts = kwargs.pop(
            "allowed_hosts",
            None,
        )
        if allowed_hosts is None:
            allowed_hosts = [host, "localhost", f"{host}:{port}", f"localhost:{port}"]
        if kwargs.get("max_request_body_size") is None:
            kwargs["max_request_body_size"] = MAX_REQUEST_BODY_SIZE
        return self.http_app(
            path=path,
            transport="streamable-http",
            stateless_http=stateless_http,
            json_response=json_response,
            host_origin_protection=True,
            allowed_hosts=allowed_hosts,
            **kwargs,
        )


# Bearer auth on every HTTP entry point (``mcp-server-kalshi``, ``fastmcp run``,
# ``http_app()``/``streamable_http_app()``): FastMCP servers default to ``auth=None``, so
# the verifier is attached at build whenever the stripped token env is non-blank. The
# localhost bind refusal stays in ``main()``, the only entry point that knows the bind host.
_auth_token = read_auth_token()
mcp = KalshiFastMCP(
    "kalshi-server",
    auth=SharedTokenVerifier(_auth_token) if _auth_token else None,
    version=__version__,
    lifespan=server_lifespan,
    instructions=KALSHI_BACKGROUND_INFO,
    cache_ttl=3600,
    cache_scope="public",
)
server = mcp
mcp.server = mcp  # Self-reference for server.server backward compatibility
streamable_http_app = mcp.streamable_http_app

if not hasattr(FunctionTool, "input_schema"):  # pragma: no branch
    FunctionTool.input_schema = property(lambda self: self.parameters)  # type: ignore[attr-defined]


def _serialize(result: Any) -> str:
    if isinstance(result, str):
        return result
    return json.dumps(result, indent=2, default=str)


def _annotations(
    read_only: bool,
    destructive: bool,
    idempotent: bool | None = None,
    open_world: bool | None = None,
) -> types.ToolAnnotations | None:
    """Build ToolAnnotations when the installed mcp version supports them, else None."""
    ann_cls = getattr(types, "ToolAnnotations", None)
    if ann_cls is None:
        return None
    try:
        kwargs: dict[str, Any] = {
            "read_only_hint": read_only,
            "destructive_hint": destructive,
        }
        if idempotent is not None:
            kwargs["idempotent_hint"] = idempotent
        if open_world is not None:
            kwargs["open_world_hint"] = open_world
        return cast(types.ToolAnnotations, ann_cls(**kwargs))
    except (TypeError, ValueError):
        legacy_kwargs: dict[str, Any] = {
            "readOnlyHint": read_only,
            "destructiveHint": destructive,
        }
        if idempotent is not None:
            legacy_kwargs["idempotentHint"] = idempotent
        if open_world is not None:
            legacy_kwargs["openWorldHint"] = open_world
        return cast(types.ToolAnnotations, ann_cls(**legacy_kwargs))


HandlerCallable = Callable[[dict[str, Any]], Coroutine[Any, Any, Any]]
WrappedHandler = Callable[
    [dict[str, Any]], Coroutine[Any, Any, list[types.TextContent]]
]


class KalshiFastMCPTool(Tool):
    def __init__(
        self,
        name: str,
        description: str,
        parameters: dict[str, Any],
        annotations: Any,
        handler: WrappedHandler,
    ) -> None:
        super().__init__(
            name=name,
            description=description,
            parameters=parameters,
            annotations=annotations,
        )
        object.__setattr__(self, "_handler", handler)

    @property
    def input_schema(self) -> dict[str, Any]:
        return self.parameters

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        try:
            handler = ToolRegistry.get_handler(self.name)
            res = await handler(arguments)
            text = res[0].text if res else ""
            is_error = bool(res and res[0].text.startswith(f"Error in {self.name}:"))
            return ToolResult(
                content=[types.TextContent(type="text", text=text)],
                is_error=is_error,
            )
        except Exception as exc:
            sanitized = redact_message(str(exc))
            return ToolResult(
                content=[
                    types.TextContent(
                        type="text", text=f"Error in {self.name}: {sanitized}"
                    )
                ],
                is_error=True,
            )


class ToolRegistry:
    _tools: dict[str, tuple[types.Tool, WrappedHandler]] = {}

    @classmethod
    def register_tool(
        cls,
        name: str,
        description: str,
        input_schema: type[MCPSchemaBaseModel],
        read_only: bool = True,
        destructive: bool = False,
        idempotent: bool | None = None,
        open_world: bool | None = None,
    ) -> Callable[[HandlerCallable], WrappedHandler]:
        def decorator(handler: HandlerCallable) -> WrappedHandler:
            @wraps(handler)
            async def wrapped_handler(
                request: dict[str, Any],
            ) -> list[types.TextContent]:
                result = await handler(request)
                return [types.TextContent(type="text", text=_serialize(result))]

            tool_annotations = _annotations(
                read_only=read_only,
                destructive=destructive,
                idempotent=idempotent,
                open_world=open_world,
            )
            cls._tools[name] = (
                types.Tool(
                    name=name,
                    description=description,
                    input_schema=input_schema.to_mcp_input_schema(),
                    annotations=tool_annotations,
                ),
                wrapped_handler,
            )
            fastmcp_tool = KalshiFastMCPTool(
                name=name,
                description=description,
                parameters=input_schema.to_mcp_input_schema(),
                annotations=tool_annotations,
                handler=wrapped_handler,
            )
            mcp.add_tool(fastmcp_tool)
            return wrapped_handler

        return decorator

    @classmethod
    def get_tools(cls) -> list[types.Tool]:
        if settings.KALSHI_READONLY:
            return [
                tool
                for tool, _ in cls._tools.values()
                if _is_read_only(tool.annotations)
            ]
        return [tool for tool, _ in cls._tools.values()]

    @classmethod
    def get_handler(cls, name: str) -> WrappedHandler:
        if name not in cls._tools:
            raise ValueError(f"Unknown tool: {name}")
        tool, handler = cls._tools[name]
        if settings.KALSHI_READONLY and not _is_read_only(tool.annotations):
            raise ValueError(
                f"Server is operating in read-only mode (KALSHI_READONLY=1); tool '{name}' is disabled."
            )
        return handler


def _copy_catalog(root: KalshiFastMCP) -> None:
    """Register every catalog tool on a fresh gateway."""
    for name, (tool, handler) in ToolRegistry._tools.items():
        dumped = tool.model_dump()
        parameters = dumped.get("inputSchema") or dumped.get("input_schema") or {}
        root.add_tool(
            KalshiFastMCPTool(
                name=name,
                description=tool.description or "",
                parameters=parameters,
                annotations=tool.annotations,
                handler=handler,
            )
        )


def _discovery_attached(root: FastMCP) -> bool:
    """True when Tool Search or Code Mode is on this server."""
    for item in root.transforms:
        if isinstance(item, RegexSearchTransform | BM25SearchTransform):
            return True
        if type(item).__name__ == "CodeMode":
            return True
    return False


def _without_writes(tools: Sequence[Tool]) -> list[Tool]:
    """Drop write tools while ``KALSHI_READONLY`` is on. Otherwise return them all."""
    if not settings.KALSHI_READONLY:
        return list(tools)
    return [tool for tool in tools if is_read_only_tool(tool)]


class _RegexSearch(RegexSearchTransform):
    """Regex Tool Search that omits write tools while the read-only gate is on."""

    async def _search(self, tools: Sequence[Tool], query: str) -> Sequence[Tool]:
        return _without_writes(await super()._search(tools, query))


class _BM25Search(BM25SearchTransform):
    """BM25 Tool Search that omits write tools while the read-only gate is on."""

    async def _search(self, tools: Sequence[Tool], query: str) -> Sequence[Tool]:
        return _without_writes(await super()._search(tools, query))


def _attach_tool_search(root: FastMCP, backend: ToolSearchBackend) -> None:
    """Attach regex (default) or BM25 Tool Search, then mark search_tools read-only."""
    if backend == "bm25":
        root.add_transform(_BM25Search())
    else:
        root.add_transform(_RegexSearch())
    root.add_transform(ReadOnlyAnnotations(TOOL_SEARCH_READ_ONLY_TOOLS))


def _code_mode_sandbox_available() -> bool:
    """True when the Code Mode sandbox (``pydantic_monty``) is importable."""
    return importlib.util.find_spec("pydantic_monty") is not None


def _attach_code_mode(root: FastMCP) -> bool:
    """Attach Code Mode when its sandbox is installed.

    Returns True when the transform was attached. A missing ``pydantic_monty``
    skips attach (install ``mcp-server-kalshi[code-mode]``).
    """
    if not _code_mode_sandbox_available():
        logger.warning(
            "Code Mode requested but pydantic-monty (the Code Mode sandbox) is not "
            "installed; skipping attach. Install the code-mode extra "
            "(mcp-server-kalshi[code-mode]) or omit --enable-code-mode."
        )
        return False
    from fastmcp.experimental.transforms.code_mode import CodeMode, GetSchemas, Search

    async def _visible_search(tools: Sequence[Tool], query: str) -> Sequence[Tool]:
        ranked = await _BM25Search(max_results=sys.maxsize)._search(tools, query)
        return _without_writes(ranked)

    root.add_transform(
        CodeMode(discovery_tools=[Search(search_fn=_visible_search), GetSchemas()])
    )
    root.add_transform(ReadOnlyAnnotations(CODE_MODE_READ_ONLY_TOOLS))
    return True


# Visibility filters tools only. ``enable(only=True)`` is not used: it disables
# every component type first, which would also hide prompts and resources.
# https://gofastmcp.com/servers/visibility
_TOOL_COMPONENTS: set[Literal["tool", "resource", "template", "prompt"]] = {"tool"}


def _catalog_tool_names(root: FastMCP) -> set[str]:
    """Return the full catalog's tool names, before an allowlist is applied.

    Runs on a worker thread with its own event loop so ``create_server`` stays
    synchronous and safe to call from inside a running loop. The subclass
    ``list_tools`` also drops writes while ``KALSHI_READONLY`` is on, so this
    uses the FastMCP implementation: the unfiltered catalog.
    """

    async def _collect() -> set[str]:
        tools = await FastMCP.list_tools(root)
        return {tool.name for tool in tools}

    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, _collect()).result()


def _apply_tool_allowlist(root: FastMCP, allowlist: frozenset[str]) -> None:
    """Expose only ``allowlist`` tools. Prompts and resources stay listed.

    Disable every tool, then enable the named ones. The later enable wins.
    """
    root.disable(components=_TOOL_COMPONENTS)
    root.enable(names=set(allowlist), components=_TOOL_COMPONENTS)


def _apply_discovery(
    root: FastMCP,
    *,
    profile: str,
    enable_tool_search: bool,
    enable_code_mode: bool,
    tool_search_backend: ToolSearchBackend,
) -> None:
    """Apply the profile filter and, on ``full`` only, Tool Search or Code Mode.

    An allowlist profile is validated against the full catalog, then applied as
    a tools-only visibility filter. ``KALSHI_READONLY=1`` composes with every
    profile through ``KalshiFastMCP.list_tools``: a job profile lists the same
    tools under that gate, because every allowlisted tool is read-only.

    The two discovery modes are mutually exclusive. Requesting either on a
    profile other than ``full`` logs a warning and leaves the flat catalog.
    """
    active = get_profile(profile)
    if enable_tool_search and enable_code_mode:
        raise ValueError(
            "Tool Search and Code Mode are mutually exclusive; enable only one "
            "discovery mode."
        )
    if active.is_allowlist:
        allowlist = validate_allowlist(active, _catalog_tool_names(root))
        _apply_tool_allowlist(root, allowlist)
    if active.readonly:
        root.add_transform(ReadOnlyToolFilter())
    if enable_tool_search:
        if active.name != "full":
            logger.warning(
                "Tool Search requested with profile=%r; attach is allowed only on "
                "profile='full'. Keeping the flat catalog.",
                active.name,
            )
        else:
            _attach_tool_search(root, tool_search_backend)
    if enable_code_mode:
        if active.name != "full":
            logger.warning(
                "Code Mode requested with profile=%r; attach is allowed only on "
                "profile='full'. Keeping the flat catalog.",
                active.name,
            )
        else:
            _attach_code_mode(root)


def create_server(
    profile: str | None = None,
    enable_tool_search: bool | None = None,
    enable_code_mode: bool | None = None,
    tool_search_backend: ToolSearchBackend | None = None,
) -> KalshiFastMCP:
    """Build a gateway with the catalog, profile, and optional discovery transforms.

    Defaults match the process settings. ``full`` with both discovery flags off
    is today's 103-tool catalog.
    """
    token = read_auth_token()
    root = KalshiFastMCP(
        "kalshi-server",
        auth=SharedTokenVerifier(token) if token else None,
        version=__version__,
        lifespan=server_lifespan,
        instructions=KALSHI_BACKGROUND_INFO,
        cache_ttl=3600,
        cache_scope="public",
    )
    root.server = root
    _copy_catalog(root)
    _apply_discovery(
        root,
        profile=profile if profile is not None else settings.KALSHI_MCP_PROFILE,
        enable_tool_search=(
            settings.KALSHI_MCP_ENABLE_TOOL_SEARCH
            if enable_tool_search is None
            else enable_tool_search
        ),
        enable_code_mode=(
            settings.KALSHI_MCP_ENABLE_CODE_MODE
            if enable_code_mode is None
            else enable_code_mode
        ),
        tool_search_backend=(
            settings.KALSHI_MCP_TOOL_SEARCH_BACKEND
            if tool_search_backend is None
            else tool_search_backend
        ),
    )
    return root


def _params(
    request: dict[str, Any],
    model: type[MCPSchemaBaseModel],
    drop: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Validate `request` against `model` and return query params (None + `drop` removed)."""
    data: dict[str, Any] = model(**request).model_dump(exclude_none=True)
    for key in drop:
        data.pop(key, None)
    return data


# =============================== Discovery ===================================
@ToolRegistry.register_tool(
    name="list_markets",
    description=(
        "Browse or filter markets. Kalshi has no free-text search, so use filters like "
        "series_ticker, event_ticker, status, or a comma-separated `tickers` list. "
        "Returns markets with prices (in dollars), status, and rules_primary."
    ),
    input_schema=ListMarketsRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_list_markets(request: dict[str, Any]) -> Any:
    return await kalshi_client.get_markets(_params(request, ListMarketsRequest))


@ToolRegistry.register_tool(
    name="get_market",
    description="Get full detail for one market by ticker, including prices, status, and rules_primary/rules_secondary.",
    input_schema=GetMarketRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_market(request: dict[str, Any]) -> Any:
    req = GetMarketRequest(**request)
    return await kalshi_client.get_market(req.ticker)


@ToolRegistry.register_tool(
    name="list_events",
    description="Browse events (each groups related markets). Filter by series_ticker/status; set with_nested_markets to include markets inline.",
    input_schema=ListEventsRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_list_events(request: dict[str, Any]) -> Any:
    return await kalshi_client.get_events(_params(request, ListEventsRequest))


@ToolRegistry.register_tool(
    name="get_event",
    description="Get an event by ticker, including its settlement_sources and (optionally) nested markets.",
    input_schema=GetEventRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_event(request: dict[str, Any]) -> Any:
    req = GetEventRequest(**request)
    if req.exclude_markets is None:
        return await kalshi_client.get_event(req.event_ticker, req.with_nested_markets)
    return await kalshi_client.get_event(
        req.event_ticker, req.with_nested_markets, exclude_markets=req.exclude_markets
    )


@ToolRegistry.register_tool(
    name="list_series",
    description="List series (recurring market templates) filtered by category/tags.",
    input_schema=ListSeriesRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_list_series(request: dict[str, Any]) -> Any:
    result = await kalshi_client.get_series_list(_params(request, ListSeriesRequest))
    if (
        isinstance(result, dict)
        and "series" in result
        and isinstance(result["series"], list)
    ):
        if len(result["series"]) > 50:
            total = len(result["series"])
            result["series"] = result["series"][:50]
            result["truncated"] = True
            result["total_series_count"] = total
            result["note"] = (
                f"Result capped to 50 items (out of {total}) to protect MCP buffer limits. "
                "Specify category or tags filter to narrow results."
            )
    return result


@ToolRegistry.register_tool(
    name="get_series",
    description=(
        "Get a series by ticker. This is where the legal contract lives: settlement_sources, "
        "additional_prohibitions, and the rules PDFs (contract_terms_url, contract_url)."
    ),
    input_schema=GetSeriesRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_series(request: dict[str, Any]) -> Any:
    req = GetSeriesRequest(**request)
    if req.include_volume is None:
        return await kalshi_client.get_series(req.series_ticker)
    return await kalshi_client.get_series(
        req.series_ticker, include_volume=req.include_volume
    )


# =============================== Research / rules ============================
@ToolRegistry.register_tool(
    name="get_market_orderbook",
    description="Get the current order book (resting YES and NO bids) for a market. Optional depth (1-100).",
    input_schema=GetMarketOrderbookRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_market_orderbook(request: dict[str, Any]) -> Any:
    req = GetMarketOrderbookRequest(**request)
    return await kalshi_client.get_market_orderbook(req.ticker, req.depth)


@ToolRegistry.register_tool(
    name="get_market_candlesticks",
    description=(
        "Get OHLC price history for a market. Defaults to the last 24h at 60-minute candles; "
        "override with period_interval (1/60/1440), lookback_hours, or explicit start_ts/end_ts."
    ),
    input_schema=GetMarketCandlesticksRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_market_candlesticks(request: dict[str, Any]) -> Any:
    req = GetMarketCandlesticksRequest(**request)
    end_ts = req.end_ts or int(time.time())
    start_ts = req.start_ts or (end_ts - (req.lookback_hours or 24) * 3600)
    return await kalshi_client.get_market_candlesticks(
        ticker=req.ticker,
        start_ts=start_ts,
        end_ts=end_ts,
        period_interval=req.period_interval,
        series_ticker=req.series_ticker,
        include_latest_before_start=req.include_latest_before_start,
    )


@ToolRegistry.register_tool(
    name="get_market_trades",
    description="Get recent public trades (executions) for a market.",
    input_schema=GetMarketTradesRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_market_trades(request: dict[str, Any]) -> Any:
    return await kalshi_client.get_market_trades(
        _params(request, GetMarketTradesRequest)
    )


@ToolRegistry.register_tool(
    name="get_market_rules",
    description=(
        "Deep settlement rules for a market: consolidates the market's rules_primary/"
        "rules_secondary/early_close_condition with the event's settlement_sources and the "
        "series' additional_prohibitions and rules-PDF links. Start here to understand how a "
        "market resolves; call fetch_rules_pdf to read the full legal contract."
    ),
    input_schema=GetMarketRulesRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_market_rules(request: dict[str, Any]) -> Any:
    req = GetMarketRulesRequest(**request)
    market_resp = await kalshi_client.get_market(req.ticker)
    market: dict[str, Any] = market_resp.get("market", market_resp)

    series_ticker = series_ticker_from_market(req.ticker)
    series: dict[str, Any] = {}
    try:
        series_resp = await kalshi_client.get_series(series_ticker)
        series = series_resp.get("series", series_resp)
    except Exception as exc:  # series lookup is best-effort
        series = {"error": f"could not load series {series_ticker}: {exc}"}

    event: dict[str, Any] = {}
    event_ticker = market.get("event_ticker")
    if event_ticker:
        try:
            event_resp = await kalshi_client.get_event(event_ticker)
            event = event_resp.get("event", event_resp)
        except Exception as exc:
            event = {"error": f"could not load event {event_ticker}: {exc}"}

    return {
        "ticker": req.ticker,
        "title": market.get("title"),
        "status": market.get("status"),
        "latest_expiration_time": market.get("latest_expiration_time"),
        "can_close_early": market.get("can_close_early"),
        "early_close_condition": market.get("early_close_condition"),
        "settlement_timer_seconds": market.get("settlement_timer_seconds"),
        "rules_primary": market.get("rules_primary"),
        "rules_secondary": market.get("rules_secondary"),
        "event_ticker": event_ticker,
        "settlement_sources": event.get("settlement_sources")
        or series.get("settlement_sources"),
        "series_ticker": series_ticker,
        "additional_prohibitions": series.get("additional_prohibitions"),
        "contract_terms_url": series.get("contract_terms_url"),
        "contract_url": series.get("contract_url"),
        "hint": "Call fetch_rules_pdf with this ticker to read the full contract terms PDF.",
    }


@ToolRegistry.register_tool(
    name="fetch_rules_pdf",
    description=(
        "Download and extract the text of a market's rules PDF so you can read the exact legal "
        "contract terms. Pass a market `ticker` or `series_ticker` (the server resolves the "
        "series' contract_terms_url or contract_url) or a direct `url`."
    ),
    input_schema=FetchRulesPdfRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=True,
)
async def handle_fetch_rules_pdf(request: dict[str, Any]) -> Any:
    req = FetchRulesPdfRequest(**request)
    url = req.url
    if not url:
        series_ticker = req.series_ticker or (
            series_ticker_from_market(req.ticker) if req.ticker else None
        )
        if not series_ticker:
            raise ValueError("Provide a url, a series_ticker, or a market ticker.")
        series_resp = await kalshi_client.get_series(series_ticker)
        series = series_resp.get("series", series_resp)
        field = (
            "contract_terms_url" if req.document == "contract_terms" else "contract_url"
        )
        candidate = series.get(field)
        if not isinstance(candidate, str) or not candidate:
            raise ValueError(
                f"Series {series_ticker} has no {field}. Available: "
                f"contract_terms_url={series.get('contract_terms_url')}, "
                f"contract_url={series.get('contract_url')}"
            )
        url = candidate
    # Shape check only; fetch_pdf_text runs the one DNS check and pins the connect.
    return await fetch_pdf_text(validate_pdf_url(url))


# =============================== Environment ================================
@ToolRegistry.register_tool(
    name="get_environment",
    description=(
        "Report which Kalshi environment this server is configured for (demo sandbox vs prod "
        "real money), the REST base URL in use, and whether trading credentials are configured. "
        "Call this to confirm the environment before trading rather than guessing."
    ),
    input_schema=EmptyRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_environment(request: dict[str, Any]) -> Any:
    return {
        "environment": settings.env_label,
        "is_production": settings.is_production,
        "base_url": settings.rest_base_url,
        "has_credentials": settings.has_credentials,
        "readonly_mode": settings.KALSHI_READONLY,
        "note": (
            "Real money is at stake; orders settle for real."
            if settings.is_production
            else "Sandbox environment; orders are simulated and no real money is at stake."
        ),
    }


# =============================== Exchange ===================================
@ToolRegistry.register_tool(
    name="get_exchange_status",
    description="Check whether the exchange and trading are currently active.",
    input_schema=EmptyRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_exchange_status(request: dict[str, Any]) -> Any:
    return await kalshi_client.get_exchange_status()


@ToolRegistry.register_tool(
    name="get_exchange_schedule",
    description="Get the exchange's standard trading hours and maintenance windows.",
    input_schema=EmptyRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_exchange_schedule(request: dict[str, Any]) -> Any:
    return await kalshi_client.get_exchange_schedule()


# =============================== Portfolio ==================================
@ToolRegistry.register_tool(
    name="get_balance",
    description="Get your account balance and portfolio value (authenticated).",
    input_schema=GetBalanceRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_balance(request: dict[str, Any]) -> Any:
    params = _params(request, GetBalanceRequest)
    if not params:
        return await kalshi_client.get_balance()
    return await kalshi_client.get_balance(params)


@ToolRegistry.register_tool(
    name="get_positions",
    description="List your current market positions (authenticated).",
    input_schema=GetPositionsRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_positions(request: dict[str, Any]) -> Any:
    return await kalshi_client.get_positions(_params(request, GetPositionsRequest))


@ToolRegistry.register_tool(
    name="get_fills",
    description="List your fills (matched trades) (authenticated).",
    input_schema=GetFillsRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_fills(request: dict[str, Any]) -> Any:
    return await kalshi_client.get_fills(_params(request, GetFillsRequest))


@ToolRegistry.register_tool(
    name="get_settlements",
    description="List your settled positions and their outcomes (authenticated).",
    input_schema=GetSettlementsRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_settlements(request: dict[str, Any]) -> Any:
    return await kalshi_client.get_settlements(_params(request, GetSettlementsRequest))


# =============================== Orders / trading ===========================
@ToolRegistry.register_tool(
    name="list_orders",
    description="List your orders (resting/canceled/executed), optionally filtered (authenticated).",
    input_schema=ListOrdersRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_list_orders(request: dict[str, Any]) -> Any:
    return await kalshi_client.get_orders(_params(request, ListOrdersRequest))


@ToolRegistry.register_tool(
    name="get_order",
    description="Get a single order by id (authenticated).",
    input_schema=GetOrderRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_order(request: dict[str, Any]) -> Any:
    req = GetOrderRequest(**request)
    return await kalshi_client.get_order(req.order_id)


def _order_preview(req: CreateOrderRequest, payload: dict[str, Any]) -> dict[str, Any]:
    est_cost_cents = req.count * req.limit_price
    return {
        "preview": True,
        "message": (
            f"[{settings.env_label}] This will {req.action.upper()} {req.count} "
            f"{req.side.upper()} contract(s) of {req.ticker} at {req.limit_price}c "
            f"({req.time_in_force}). Estimated "
            f"{'cost' if req.action == 'buy' else 'proceeds'}: "
            f"${est_cost_cents / 100:.2f}. Re-run with confirm=true to place."
        ),
        "environment": settings.env_label,
        "order": {
            "ticker": req.ticker,
            "action": req.action,
            "side": req.side,
            "count": req.count,
            "limit_price_cents": req.limit_price,
            "time_in_force": req.time_in_force,
        },
        "kalshi_v2_payload": payload,
        "confirm_required": True,
    }


@ToolRegistry.register_tool(
    name="create_order",
    description=(
        "Place a limit order using the intuitive buy/sell + yes/no model with a cents price. "
        "SAFETY: returns a preview and places NOTHING unless confirm=true. Honors the demo/prod "
        "environment the server is configured for."
    ),
    input_schema=CreateOrderRequest,
    read_only=False,
    destructive=True,
    idempotent=False,
    open_world=False,
)
async def handle_create_order(request: dict[str, Any]) -> Any:
    req = CreateOrderRequest(**request)
    payload = build_create_order_payload(
        ticker=req.ticker,
        action=req.action,
        side=req.side,
        count=req.count,
        limit_price_cents=req.limit_price,
        time_in_force=req.time_in_force,
        post_only=req.post_only,
        reduce_only=req.reduce_only,
        client_order_id=req.client_order_id or str(uuid.uuid4()),
        expiration_ts=req.expiration_ts,
        order_group_id=req.order_group_id,
        cancel_order_on_pause=req.cancel_order_on_pause,
        subaccount=req.subaccount,
        exchange_index=req.exchange_index,
    )
    if not req.confirm:
        return _order_preview(req, payload)
    result = await kalshi_client.create_order(payload)
    return {
        "placed": True,
        "environment": settings.env_label,
        "submitted": payload,
        "result": result,
    }


@ToolRegistry.register_tool(
    name="cancel_order",
    description=(
        "Cancel a resting order by id (authenticated). SAFETY: returns a preview and cancels "
        "NOTHING unless confirm=true."
    ),
    input_schema=CancelOrderRequest,
    read_only=False,
    destructive=True,
    idempotent=True,
    open_world=False,
)
async def handle_cancel_order(request: dict[str, Any]) -> Any:
    req = CancelOrderRequest(**request)
    query = _params(request, CancelOrderRequest, drop=("order_id", "confirm"))
    if not req.confirm:
        return {
            "preview": True,
            "message": (
                f"[{settings.env_label}] Cancel order {req.order_id}. "
                "Re-run with confirm=true to cancel."
            ),
            "environment": settings.env_label,
            "order_id": req.order_id,
            "confirm_required": True,
            **({"query": query} if query else {}),
        }
    if not query:
        return await kalshi_client.cancel_order(req.order_id)
    return await kalshi_client.cancel_order(req.order_id, query)


@ToolRegistry.register_tool(
    name="amend_order",
    description=(
        "Amend a resting order's price and/or total count. SAFETY: returns a preview and applies "
        "NOTHING unless confirm=true."
    ),
    input_schema=AmendOrderRequest,
    read_only=False,
    destructive=True,
    idempotent=False,
    open_world=False,
)
async def handle_amend_order(request: dict[str, Any]) -> Any:
    req = AmendOrderRequest(**request)
    payload = build_amend_order_payload(
        ticker=req.ticker,
        action=req.action,
        side=req.side,
        count=req.count,
        limit_price_cents=req.limit_price,
        updated_client_order_id=req.updated_client_order_id,
        client_order_id=req.client_order_id,
        expiration_time=req.expiration_time,
        exchange_index=req.exchange_index,
    )
    query = {"subaccount": req.subaccount} if req.subaccount is not None else None
    if not req.confirm:
        return {
            "preview": True,
            "message": (
                f"[{settings.env_label}] Amend order {req.order_id} to {req.count} "
                f"{req.side.upper()} @ {req.limit_price}c. Re-run with confirm=true to apply."
            ),
            "environment": settings.env_label,
            "kalshi_v2_payload": payload,
            "confirm_required": True,
            **({"query": query} if query else {}),
        }
    if query is None:
        result = await kalshi_client.amend_order(req.order_id, payload)
    else:
        result = await kalshi_client.amend_order(req.order_id, payload, query)
    return {"amended": True, "environment": settings.env_label, "result": result}


@ToolRegistry.register_tool(
    name="decrease_order",
    description=(
        "Decrease a resting order's remaining count. Provide exactly one of reduce_by or "
        "reduce_to. SAFETY: returns a preview and applies NOTHING unless confirm=true."
    ),
    input_schema=DecreaseOrderRequest,
    read_only=False,
    destructive=True,
    idempotent=False,
    open_world=False,
)
async def handle_decrease_order(request: dict[str, Any]) -> Any:
    req = DecreaseOrderRequest(**request)
    payload = build_decrease_order_payload(
        req.reduce_by,
        req.reduce_to,
        exchange_index=req.exchange_index,
        market_ticker=req.market_ticker,
    )
    query = {"subaccount": req.subaccount} if req.subaccount is not None else None
    if not req.confirm:
        return {
            "preview": True,
            "message": (
                f"[{settings.env_label}] Decrease order {req.order_id}. "
                "Re-run with confirm=true to apply."
            ),
            "environment": settings.env_label,
            "order_id": req.order_id,
            "kalshi_v2_payload": payload,
            "confirm_required": True,
            **({"query": query} if query else {}),
        }
    if query is None:
        return await kalshi_client.decrease_order(req.order_id, payload)
    return await kalshi_client.decrease_order(req.order_id, payload, query)


# ========================== Batch Orders & Groups ============================
@ToolRegistry.register_tool(
    name="batch_create_orders",
    description=(
        "Place multiple limit orders in one batched request (V2). Kalshi scales the maximum "
        "batch size with your API tier and reports errors per order. "
        "SAFETY: returns a simulation preview unless 'confirm=true' is passed explicitly."
    ),
    input_schema=BatchCreateOrdersRequest,
    read_only=False,
    destructive=True,
    idempotent=False,
    open_world=False,
)
async def handle_batch_create_orders(request: dict[str, Any]) -> Any:
    req = BatchCreateOrdersRequest(**request)
    order_payloads: list[dict[str, Any]] = []
    previews: list[dict[str, Any]] = []
    for item in req.orders:
        client_order_id = item.client_order_id or str(uuid.uuid4())
        p = build_create_order_payload(
            ticker=item.ticker,
            action=item.action,
            side=item.side,
            count=item.count,
            limit_price_cents=item.limit_price,
            time_in_force=item.time_in_force,
            post_only=item.post_only,
            reduce_only=item.reduce_only,
            expiration_ts=item.expiration_ts,
            client_order_id=client_order_id,
            order_group_id=item.order_group_id,
            cancel_order_on_pause=item.cancel_order_on_pause,
            subaccount=item.subaccount,
            exchange_index=item.exchange_index,
        )
        order_payloads.append(p)
        previews.append(
            {
                "ticker": item.ticker,
                "intent": f"{item.action.upper()} {item.count:g}x {item.side.upper()} @ {item.limit_price}¢",
                "kalshi_v2_payload": p,
            }
        )
    if not req.confirm:
        return {
            "preview": True,
            "environment": settings.env_label,
            "batch_size": len(order_payloads),
            "orders": previews,
            "confirm_required": True,
        }
    result = await kalshi_client.batch_create_orders(order_payloads)
    return {
        "placed": True,
        "environment": settings.env_label,
        "batch_size": len(order_payloads),
        "result": result,
    }


@ToolRegistry.register_tool(
    name="batch_cancel_orders",
    description=(
        "Cancel multiple resting orders in one batched request (V2). Kalshi scales the maximum "
        "batch size with your API tier and reports errors per order. Pass exactly one of "
        "order_ids or orders, not both. SAFETY: returns a "
        "preview and cancels NOTHING unless confirm=true."
    ),
    input_schema=BatchCancelOrdersRequest,
    read_only=False,
    destructive=True,
    idempotent=True,
    open_world=False,
)
async def handle_batch_cancel_orders(request: dict[str, Any]) -> Any:
    req = BatchCancelOrdersRequest(**request)
    items: list[dict[str, Any]] | None = (
        [o.model_dump(exclude_none=True) for o in req.orders]
        if req.orders is not None
        else None
    )
    order_ids = (
        [i["order_id"] for i in items] if items is not None else req.order_ids or []
    )
    if not req.confirm:
        return {
            "preview": True,
            "message": (
                f"[{settings.env_label}] Cancel {len(order_ids)} order(s). "
                "Re-run with confirm=true to cancel."
            ),
            "environment": settings.env_label,
            "order_ids": order_ids,
            "count": len(order_ids),
            "confirm_required": True,
            **({"orders": items} if items is not None else {}),
        }
    if items is None:
        result = await kalshi_client.batch_cancel_orders(order_ids)
    else:
        result = await kalshi_client.batch_cancel_orders(items=items)
    return {
        "canceled": True,
        "environment": settings.env_label,
        "count": len(order_ids),
        "result": result,
    }


FCM_ONLY_403_MESSAGE = (
    "Kalshi API 403 permission_denied: get_total_resting_order_value calls an "
    'FCM-only endpoint. Kalshi: "This endpoint is only intended for use by FCM '
    'members (rare)." Regular member accounts cannot use it; use '
    "list_orders(status='resting') to review resting orders."
)


@ToolRegistry.register_tool(
    name="get_total_resting_order_value",
    description=(
        "FCM members only. Get the total value of resting orders "
        "(GET /portfolio/summary/total_resting_order_value). The response carries "
        "total_resting_order_value_dollars (a dollar string); Kalshi's OpenAPI spec "
        "v3.40.0 marks the integer total_resting_order_value deprecated. Kalshi: "
        '"This endpoint is only intended for use by FCM members (rare)." Regular '
        "member accounts get 403 permission_denied; use list_orders(status='resting') "
        "instead."
    ),
    input_schema=GetTotalRestingOrderValueRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_total_resting_order_value(request: dict[str, Any]) -> Any:
    try:
        return await kalshi_client.get_total_resting_order_value()
    except KalshiAPIError as exc:
        if exc.status_code != 403:
            raise
    raise PermissionError(FCM_ONLY_403_MESSAGE) from None


@ToolRegistry.register_tool(
    name="get_tags_by_categories",
    description="Get taxonomy tags grouped by series categories for market discovery.",
    input_schema=GetTagsByCategoriesRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_tags_by_categories(request: dict[str, Any]) -> Any:
    return await kalshi_client.get_tags_by_categories()


@ToolRegistry.register_tool(
    name="get_sports_filters",
    description="Get sport-level search and filtering taxonomies.",
    input_schema=GetSportsFiltersRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_sports_filters(request: dict[str, Any]) -> Any:
    return await kalshi_client.get_sports_filters()


@ToolRegistry.register_tool(
    name="get_milestones",
    description="Browse milestone trackers across sports games, elections, and events.",
    input_schema=GetMilestonesRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_milestones(request: dict[str, Any]) -> Any:
    params = _params(request, GetMilestonesRequest)
    return await kalshi_client.get_milestones(params)


@ToolRegistry.register_tool(
    name="get_milestone",
    description="Get detailed milestone status and properties by milestone ID.",
    input_schema=GetMilestoneRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_milestone(request: dict[str, Any]) -> Any:
    req = GetMilestoneRequest(**request)
    return await kalshi_client.get_milestone(req.milestone_id)


@ToolRegistry.register_tool(
    name="get_event_live_data",
    description=(
        "Get real-time live scoreboard/game state data for an event ticker "
        "(GET /live_data/events/{event_ticker}). A 404 means Kalshi has no live "
        'data for that event (docs: "Live data not found"; '
        "https://docs.kalshi.com/openapi.yaml)."
    ),
    input_schema=GetEventLiveDataRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_event_live_data(request: dict[str, Any]) -> Any:
    req = GetEventLiveDataRequest(**request)
    if req.range is None:
        return await kalshi_client.get_event_live_data(req.event_ticker)
    return await kalshi_client.get_event_live_data(
        req.event_ticker, range_hint=req.range
    )


@ToolRegistry.register_tool(
    name="list_multivariate_collections",
    description="List multivariate / combo and parlay market collections.",
    input_schema=ListMultivariateCollectionsRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_list_multivariate_collections(request: dict[str, Any]) -> Any:
    params = _params(request, ListMultivariateCollectionsRequest)
    return await kalshi_client.list_multivariate_collections(params)


@ToolRegistry.register_tool(
    name="get_multivariate_collection",
    description="Get details and component markets for a multivariate / combo collection.",
    input_schema=GetMultivariateCollectionRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_multivariate_collection(request: dict[str, Any]) -> Any:
    req = GetMultivariateCollectionRequest(**request)
    return await kalshi_client.get_multivariate_collection(req.collection_ticker)


@ToolRegistry.register_tool(
    name="list_order_groups",
    description=(
        "List order groups (authenticated). An order group caps matched contracts over a rolling "
        "15-second window; when the limit is hit, all orders in the group are canceled and new "
        "orders are rejected until the group is reset."
    ),
    input_schema=ListOrderGroupsRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_list_order_groups(request: dict[str, Any]) -> Any:
    params = _params(request, ListOrderGroupsRequest)
    return await kalshi_client.list_order_groups(params)


@ToolRegistry.register_tool(
    name="get_order_group_multipliers",
    description=(
        "Get the order group multipliers the authenticated user has set "
        "(GET /portfolio/order_group_multipliers). Markets left at the default "
        "of 1 are not listed, and a recent update can take a moment to appear."
    ),
    input_schema=GetOrderGroupMultipliersRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_order_group_multipliers(request: dict[str, Any]) -> Any:
    return await kalshi_client.get_order_group_multipliers(
        _params(request, GetOrderGroupMultipliersRequest)
    )


@ToolRegistry.register_tool(
    name="cancel_order_group",
    description=(
        "Delete an order group and cancel all orders in it (authenticated). SAFETY: returns a preview "
        "and cancels NOTHING unless confirm=true."
    ),
    input_schema=CancelOrderGroupRequest,
    read_only=False,
    destructive=True,
    idempotent=True,
    open_world=False,
)
async def handle_cancel_order_group(request: dict[str, Any]) -> Any:
    req = CancelOrderGroupRequest(**request)
    query = _params(
        request, CancelOrderGroupRequest, drop=("order_group_id", "confirm")
    )
    if not req.confirm:
        return {
            "preview": True,
            "message": (
                f"[{settings.env_label}] Cancel order group {req.order_group_id}. "
                "Re-run with confirm=true to cancel."
            ),
            "environment": settings.env_label,
            "order_group_id": req.order_group_id,
            "confirm_required": True,
            **({"query": query} if query else {}),
        }
    if not query:
        result = await kalshi_client.cancel_order_group(req.order_group_id)
    else:
        result = await kalshi_client.cancel_order_group(req.order_group_id, query)
    return {"canceled": True, "environment": settings.env_label, "result": result}


# =============================== Server wiring ===============================
async def handle_list_tools() -> list[types.Tool]:
    return ToolRegistry.get_tools()


# ===================== Spec v3.36.0 reads (historical/batch/account) ==========
@ToolRegistry.register_tool(
    name="get_historical_cutoff",
    description=(
        "Get historical archive cutoff timestamps (GET /historical/cutoff). Use these "
        "to route markets, trades, fills, orders, and positions between live and "
        "historical endpoints."
    ),
    input_schema=GetHistoricalCutoffRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_historical_cutoff(request: dict[str, Any]) -> Any:
    return await kalshi_client.get_historical_cutoff()


@ToolRegistry.register_tool(
    name="list_historical_markets",
    description=(
        "List markets archived to the historical database (GET /historical/markets). "
        "Filters are mutually exclusive."
    ),
    input_schema=ListHistoricalMarketsRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_list_historical_markets(request: dict[str, Any]) -> Any:
    return await kalshi_client.list_historical_markets(
        _params(request, ListHistoricalMarketsRequest)
    )


@ToolRegistry.register_tool(
    name="get_historical_market",
    description="Get one archived market by ticker (GET /historical/markets/{ticker}).",
    input_schema=GetHistoricalMarketRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_historical_market(request: dict[str, Any]) -> Any:
    req = GetHistoricalMarketRequest(**request)
    return await kalshi_client.get_historical_market(req.ticker)


@ToolRegistry.register_tool(
    name="get_historical_market_candlesticks",
    description=(
        "Get candlesticks for an archived market "
        "(GET /historical/markets/{ticker}/candlesticks). period_interval: 1, 60, or 1440."
    ),
    input_schema=GetHistoricalMarketCandlesticksRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_historical_market_candlesticks(request: dict[str, Any]) -> Any:
    req = GetHistoricalMarketCandlesticksRequest(**request)
    return await kalshi_client.get_historical_market_candlesticks(
        ticker=req.ticker,
        start_ts=req.start_ts,
        end_ts=req.end_ts,
        period_interval=req.period_interval,
    )


@ToolRegistry.register_tool(
    name="get_historical_trades",
    description=(
        "Get public trades older than the historical cutoff (GET /historical/trades)."
    ),
    input_schema=GetHistoricalTradesRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_historical_trades(request: dict[str, Any]) -> Any:
    return await kalshi_client.get_historical_trades(
        _params(request, GetHistoricalTradesRequest)
    )


@ToolRegistry.register_tool(
    name="get_historical_fills",
    description=(
        "Get authenticated fills older than the historical cutoff "
        "(GET /historical/fills)."
    ),
    input_schema=GetHistoricalFillsRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_historical_fills(request: dict[str, Any]) -> Any:
    return await kalshi_client.get_historical_fills(
        _params(request, GetHistoricalFillsRequest)
    )


@ToolRegistry.register_tool(
    name="list_historical_orders",
    description=(
        "List canceled/executed orders archived to historical storage "
        "(GET /historical/orders). Resting orders stay on list_orders."
    ),
    input_schema=ListHistoricalOrdersRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_list_historical_orders(request: dict[str, Any]) -> Any:
    return await kalshi_client.list_historical_orders(
        _params(request, ListHistoricalOrdersRequest)
    )


@ToolRegistry.register_tool(
    name="get_historical_positions",
    description=(
        "Get settled positions after live-to-historical handoff "
        "(GET /historical/positions)."
    ),
    input_schema=GetHistoricalPositionsRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_historical_positions(request: dict[str, Any]) -> Any:
    return await kalshi_client.get_historical_positions(
        _params(request, GetHistoricalPositionsRequest)
    )


@ToolRegistry.register_tool(
    name="batch_get_market_candlesticks",
    description=(
        "Batch-get candlesticks for up to 100 markets (GET /markets/candlesticks)."
    ),
    input_schema=BatchGetMarketCandlesticksRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_batch_get_market_candlesticks(request: dict[str, Any]) -> Any:
    return await kalshi_client.batch_get_market_candlesticks(
        _params(request, BatchGetMarketCandlesticksRequest)
    )


@ToolRegistry.register_tool(
    name="get_live_data_batch",
    description=(
        "Get live data for multiple milestones (GET /live_data/batch). Pass up to 100 "
        "milestone_ids."
    ),
    input_schema=GetLiveDataBatchRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_live_data_batch(request: dict[str, Any]) -> Any:
    return await kalshi_client.get_live_data_batch(
        _params(request, GetLiveDataBatchRequest)
    )


@ToolRegistry.register_tool(
    name="get_account_limits",
    description=(
        "Get Predictions API usage tier and token-bucket limits (GET /account/limits)."
    ),
    input_schema=GetAccountLimitsRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_account_limits(request: dict[str, Any]) -> Any:
    return await kalshi_client.get_account_limits()


@ToolRegistry.register_tool(
    name="get_account_endpoint_costs",
    description=(
        "List API v2 endpoints whose token cost differs from the default "
        "(GET /account/endpoint_costs)."
    ),
    input_schema=GetAccountEndpointCostsRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_account_endpoint_costs(request: dict[str, Any]) -> Any:
    return await kalshi_client.get_account_endpoint_costs()


@ToolRegistry.register_tool(
    name="get_order_queue_positions",
    description=(
        "Get queue positions for resting orders "
        "(GET /portfolio/orders/queue_positions). Pass market_tickers or "
        "event_ticker. The spec lists both as optional "
        "(https://docs.kalshi.com/openapi.yaml), but the production API "
        "returns 400 when neither is set, so one is required."
    ),
    input_schema=GetOrderQueuePositionsRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_order_queue_positions(request: dict[str, Any]) -> Any:
    return await kalshi_client.get_order_queue_positions(
        _params(request, GetOrderQueuePositionsRequest)
    )


@ToolRegistry.register_tool(
    name="get_order_queue_position",
    description=(
        "Get one order queue position "
        "(GET /portfolio/orders/{order_id}/queue_position)."
    ),
    input_schema=GetOrderQueuePositionRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_order_queue_position(request: dict[str, Any]) -> Any:
    req = GetOrderQueuePositionRequest(**request)
    return await kalshi_client.get_order_queue_position(req.order_id)


@ToolRegistry.register_tool(
    name="list_deposits",
    description="Get deposit history (GET /portfolio/deposits).",
    input_schema=ListDepositsRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_list_deposits(request: dict[str, Any]) -> Any:
    return await kalshi_client.list_deposits(_params(request, ListDepositsRequest))


@ToolRegistry.register_tool(
    name="list_withdrawals",
    description="Get withdrawal history (GET /portfolio/withdrawals).",
    input_schema=ListWithdrawalsRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_list_withdrawals(request: dict[str, Any]) -> Any:
    return await kalshi_client.list_withdrawals(
        _params(request, ListWithdrawalsRequest)
    )


@ToolRegistry.register_tool(
    name="get_subaccount_balances",
    description=(
        "Get balances for all subaccounts including primary "
        "(GET /portfolio/subaccounts/balances)."
    ),
    input_schema=GetSubaccountBalancesRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_subaccount_balances(request: dict[str, Any]) -> Any:
    return await kalshi_client.get_subaccount_balances()


@ToolRegistry.register_tool(
    name="list_subaccount_transfers",
    description=(
        "List transfers between subaccounts (GET /portfolio/subaccounts/transfers)."
    ),
    input_schema=ListSubaccountTransfersRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_list_subaccount_transfers(request: dict[str, Any]) -> Any:
    return await kalshi_client.list_subaccount_transfers(
        _params(request, ListSubaccountTransfersRequest)
    )


@ToolRegistry.register_tool(
    name="get_subaccount_netting",
    description=(
        "Get netting-enabled settings for all subaccounts "
        "(GET /portfolio/subaccounts/netting)."
    ),
    input_schema=GetSubaccountNettingRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_subaccount_netting(request: dict[str, Any]) -> Any:
    return await kalshi_client.get_subaccount_netting()


# ===================== Spec v3.36.0 reads (communications / rfq batches) =====
@ToolRegistry.register_tool(
    name="list_rfq_batches",
    description=(
        "List RFQ batches, most recently updated first, each with its child RFQs "
        "in request order (GET /communications/rfq_batches). A page holds at most "
        "limit batches (1-20, default 20) and stops before its child RFQs would "
        "exceed 100. Pass cursors back unchanged. user_filter=self lists only "
        "your batches. Kalshi lists this endpoint in its OpenAPI spec but hides "
        "it from the published docs until RFQ batches launch."
    ),
    input_schema=ListRFQBatchesRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_list_rfq_batches(request: dict[str, Any]) -> Any:
    return await kalshi_client.list_rfq_batches(_params(request, ListRFQBatchesRequest))


@ToolRegistry.register_tool(
    name="get_rfq_batch",
    description=(
        "Get one RFQ batch, with its child RFQs in request order "
        "(GET /communications/rfq_batches/{rfq_batch_id}). Kalshi lists this "
        "endpoint in its OpenAPI spec but hides it from the published docs until "
        "RFQ batches launch."
    ),
    input_schema=GetRFQBatchRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_rfq_batch(request: dict[str, Any]) -> Any:
    req = GetRFQBatchRequest(**request)
    return await kalshi_client.get_rfq_batch(req.rfq_batch_id)


@ToolRegistry.register_tool(
    name="get_rfq_batch_best_quotes",
    description=(
        "Get the best open bid on each side of every child of your RFQ batch "
        "(GET /communications/rfq_batches/{rfq_batch_id}/best_quotes). Makers are "
        "not identified. Only the batch creator can read these, and a batch that "
        "is no longer open has none. Kalshi lists this endpoint in its OpenAPI "
        "spec (https://docs.kalshi.com/openapi.yaml) but hides it from the "
        "published docs until RFQ batches launch. A 404 is expected until Kalshi "
        "enables RFQ batches for the account."
    ),
    input_schema=GetRFQBatchBestQuotesRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_rfq_batch_best_quotes(request: dict[str, Any]) -> Any:
    req = GetRFQBatchBestQuotesRequest(**request)
    return await kalshi_client.get_rfq_batch_best_quotes(req.rfq_batch_id)


@ToolRegistry.register_tool(
    name="get_rfq_batch_quotes",
    description=(
        "List the batch quotes on an RFQ batch that are visible to you "
        "(GET /communications/rfq_batches/{rfq_batch_id}/quotes). A maker sees "
        "its own batch quote; once the batch is accepted, only the children that "
        "maker won. The creator sees each winning maker's quotes after accept, "
        "and uses get_rfq_batch_best_quotes while the batch is open. Kalshi lists "
        "this endpoint in its OpenAPI spec but hides it from the published docs "
        "until RFQ batches launch."
    ),
    input_schema=GetRFQBatchQuotesRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_rfq_batch_quotes(request: dict[str, Any]) -> Any:
    req = GetRFQBatchQuotesRequest(**request)
    return await kalshi_client.get_rfq_batch_quotes(req.rfq_batch_id)


# ============ Spec v3.36.0 reads (GET paths that had no client method) ========
@ToolRegistry.register_tool(
    name="get_event_contract_exit_triggers",
    description=(
        "Get the take-profit / stop-loss bracket on a position "
        "(GET /portfolio/positions/{ticker}/exit_trigger). exit_triggers lists live "
        "brackets, and exit_trigger is the most recently updated bracket, including "
        "a terminal one. Kalshi hides this endpoint from the published docs until "
        "event-contract take-profit / stop-loss launches."
    ),
    input_schema=GetEventContractExitTriggersRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_event_contract_exit_triggers(request: dict[str, Any]) -> Any:
    req = GetEventContractExitTriggersRequest(**request)
    return await kalshi_client.get_event_contract_exit_triggers(
        req.ticker,
        _params(request, GetEventContractExitTriggersRequest, drop=("ticker",)),
    )


@ToolRegistry.register_tool(
    name="get_series_fee_changes",
    description="Get series fee changes (GET /series/fee_changes).",
    input_schema=GetSeriesFeeChangesRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_series_fee_changes(request: dict[str, Any]) -> Any:
    return await kalshi_client.get_series_fee_changes(
        _params(request, GetSeriesFeeChangesRequest)
    )


@ToolRegistry.register_tool(
    name="get_exchange_user_data_timestamp",
    description=(
        "Get an approximate timestamp of when balance, order, fill, and position "
        "reads were last validated (GET /exchange/user_data_timestamp). Exchange "
        "events can lag these REST reads."
    ),
    input_schema=GetExchangeUserDataTimestampRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_exchange_user_data_timestamp(request: dict[str, Any]) -> Any:
    GetExchangeUserDataTimestampRequest(**request)
    return await kalshi_client.get_exchange_user_data_timestamp()


@ToolRegistry.register_tool(
    name="get_market_orderbooks",
    description=(
        "Get order books for up to 100 markets (GET /markets/orderbooks). Returns "
        "yes bids and no bids only, one book per requested ticker, in request order. "
        "A ticker with no book is returned with empty arrays."
    ),
    input_schema=GetMarketOrderbooksRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_market_orderbooks(request: dict[str, Any]) -> Any:
    return await kalshi_client.get_market_orderbooks(
        _params(request, GetMarketOrderbooksRequest)
    )


@ToolRegistry.register_tool(
    name="get_event_candlesticks",
    description=(
        "Get candlesticks aggregated across the markets of one event "
        "(GET /series/{series_ticker}/events/{ticker}/candlesticks). "
        "period_interval is 1, 60, or 1440."
    ),
    input_schema=GetEventCandlesticksRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_event_candlesticks(request: dict[str, Any]) -> Any:
    req = GetEventCandlesticksRequest(**request)
    return await kalshi_client.get_event_candlesticks(
        req.series_ticker,
        req.ticker,
        _params(
            request,
            GetEventCandlesticksRequest,
            drop=("series_ticker", "ticker"),
        ),
    )


@ToolRegistry.register_tool(
    name="list_multivariate_events",
    description=(
        "List multivariate (combo) events (GET /events/multivariate). "
        "collection_ticker cannot be used together with series_ticker."
    ),
    input_schema=ListMultivariateEventsRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_list_multivariate_events(request: dict[str, Any]) -> Any:
    return await kalshi_client.list_multivariate_events(
        _params(request, ListMultivariateEventsRequest)
    )


@ToolRegistry.register_tool(
    name="get_event_fee_changes",
    description=(
        "Get event fee overrides on top of the parent series fee "
        "(GET /events/fee_changes). Null fee_type_override and "
        "fee_multiplier_override mean the override is cleared."
    ),
    input_schema=GetEventFeeChangesRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_event_fee_changes(request: dict[str, Any]) -> Any:
    return await kalshi_client.get_event_fee_changes(
        _params(request, GetEventFeeChangesRequest)
    )


@ToolRegistry.register_tool(
    name="get_event_metadata",
    description=(
        "Get metadata for one event by ticker (GET /events/{event_ticker}/metadata). "
        "Returns only the event's metadata."
    ),
    input_schema=GetEventMetadataRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_event_metadata(request: dict[str, Any]) -> Any:
    req = GetEventMetadataRequest(**request)
    return await kalshi_client.get_event_metadata(req.event_ticker)


@ToolRegistry.register_tool(
    name="get_event_forecast_percentile_history",
    description=(
        "Get historical raw and formatted forecast numbers for an event at "
        "specific percentiles "
        "(GET /series/{series_ticker}/events/{ticker}/forecast_percentile_history). "
        "Needs a Kalshi API key (KALSHI_API_KEY plus a private key) and is refused "
        "locally without one, in any profile. period_interval 0 is a 5-second "
        "bucket; 1, 60, and 1440 are minute-based."
    ),
    input_schema=GetEventForecastPercentileHistoryRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_event_forecast_percentile_history(request: dict[str, Any]) -> Any:
    req = GetEventForecastPercentileHistoryRequest(**request)
    return await kalshi_client.get_event_forecast_percentile_history(
        req.series_ticker,
        req.ticker,
        _params(
            request,
            GetEventForecastPercentileHistoryRequest,
            drop=("series_ticker", "ticker"),
        ),
    )


@ToolRegistry.register_tool(
    name="get_order_group",
    description=(
        "Get one order group, including its order IDs and auto-cancel status "
        "(GET /portfolio/order_groups/{order_group_id})."
    ),
    input_schema=GetOrderGroupRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_order_group(request: dict[str, Any]) -> Any:
    req = GetOrderGroupRequest(**request)
    return await kalshi_client.get_order_group(
        req.order_group_id,
        _params(request, GetOrderGroupRequest, drop=("order_group_id",)),
    )


@ToolRegistry.register_tool(
    name="list_intra_exchange_instance_transfers",
    description=(
        "List intra-exchange account transfer history "
        "(GET /portfolio/intra_exchange_instance_transfers)."
    ),
    input_schema=ListIntraExchangeInstanceTransfersRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_list_intra_exchange_instance_transfers(
    request: dict[str, Any],
) -> Any:
    return await kalshi_client.list_intra_exchange_instance_transfers(
        _params(request, ListIntraExchangeInstanceTransfersRequest)
    )


@ToolRegistry.register_tool(
    name="get_intra_exchange_instance_transfer",
    description=(
        "Get one intra-exchange account transfer by id "
        "(GET /portfolio/intra_exchange_instance_transfers/{transfer_id})."
    ),
    input_schema=GetIntraExchangeInstanceTransferRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_intra_exchange_instance_transfer(request: dict[str, Any]) -> Any:
    req = GetIntraExchangeInstanceTransferRequest(**request)
    return await kalshi_client.get_intra_exchange_instance_transfer(req.transfer_id)


@ToolRegistry.register_tool(
    name="get_credit_history",
    description=(
        "Get the authenticated member's credit history, newest first "
        "(GET /portfolio/credit_history). min_ts is inclusive and max_ts is exclusive, "
        "both applied to credit creation time."
    ),
    input_schema=GetCreditHistoryRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_credit_history(request: dict[str, Any]) -> Any:
    return await kalshi_client.get_credit_history(
        _params(request, GetCreditHistoryRequest)
    )


@ToolRegistry.register_tool(
    name="get_communications_id",
    description=(
        "Get the communications ID of the logged-in user (GET /communications/id)."
    ),
    input_schema=GetCommunicationsIdRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_communications_id(request: dict[str, Any]) -> Any:
    GetCommunicationsIdRequest(**request)
    return await kalshi_client.get_communications_id()


@ToolRegistry.register_tool(
    name="list_block_trade_proposals",
    description=(
        "List block trade proposals visible to the authenticated user "
        "(GET /communications/block-trade-proposals). status is a free string in "
        "the spec; it does not publish the allowed values."
    ),
    input_schema=ListBlockTradeProposalsRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_list_block_trade_proposals(request: dict[str, Any]) -> Any:
    return await kalshi_client.list_block_trade_proposals(
        _params(request, ListBlockTradeProposalsRequest)
    )


@ToolRegistry.register_tool(
    name="list_rfqs",
    description=(
        "List RFQs (GET /communications/rfqs). Pass cursors back unchanged. "
        "user_filter=self filters to the authenticated user. A malformed cursor "
        "returns HTTP 400. status is a free string in the spec; it does not publish the "
        "allowed values."
    ),
    input_schema=ListRFQsRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_list_rfqs(request: dict[str, Any]) -> Any:
    return await kalshi_client.list_rfqs(_params(request, ListRFQsRequest))


@ToolRegistry.register_tool(
    name="get_rfq",
    description="Get one RFQ by id (GET /communications/rfqs/{rfq_id}).",
    input_schema=GetRFQRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_rfq(request: dict[str, Any]) -> Any:
    req = GetRFQRequest(**request)
    return await kalshi_client.get_rfq(req.rfq_id)


@ToolRegistry.register_tool(
    name="get_rfq_quote",
    description=(
        "Get one quote scoped to its RFQ "
        "(GET /communications/rfqs/{rfq_id}/quotes/{quote_id})."
    ),
    input_schema=GetRFQQuoteRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_rfq_quote(request: dict[str, Any]) -> Any:
    req = GetRFQQuoteRequest(**request)
    return await kalshi_client.get_rfq_quote(req.rfq_id, req.quote_id)


@ToolRegistry.register_tool(
    name="list_quotes",
    description=(
        "List quotes visible to you (GET /communications/quotes). With rfq_id, quotes "
        "are sorted on the RFQ's main side. user_filter=self lists quotes you created and "
        "rfq_user_filter=self lists quotes responding to your RFQs. "
        "rfq_creator_subtrader_id is FCM members only. status "
        "is a free string in the spec; it does not publish the allowed values. "
        "Pass cursors back unchanged."
    ),
    input_schema=ListQuotesRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_list_quotes(request: dict[str, Any]) -> Any:
    return await kalshi_client.list_quotes(_params(request, ListQuotesRequest))


@ToolRegistry.register_tool(
    name="get_quote_stats",
    description=(
        "Get how many of your latest 10,000 accepted quotes you confirmed, and "
        "how many count toward the quote timeout "
        "(GET /communications/quotes/stats). Counts are split into single RFQs "
        "and RFQ batches."
    ),
    input_schema=GetQuoteStatsRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_quote_stats(request: dict[str, Any]) -> Any:
    GetQuoteStatsRequest(**request)
    return await kalshi_client.get_quote_stats()


@ToolRegistry.register_tool(
    name="list_api_keys",
    description=(
        "List API keys for the authenticated user (GET /api_keys). "
        "fcm_subtrader_id returns only keys bound to that FCM subtrader; only FCM "
        "members hold bound keys. Omit it to return every key."
    ),
    input_schema=ListApiKeysRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_list_api_keys(request: dict[str, Any]) -> Any:
    return await kalshi_client.list_api_keys(_params(request, ListApiKeysRequest))


@ToolRegistry.register_tool(
    name="get_account_api_usage_level_volume_progress",
    description=(
        "Get the authenticated user's trading-volume progress toward volume-based "
        "API usage tiers for the predictions (event_contract) lane "
        "(GET /account/api_usage_level/volume_progress). Volume figures are "
        "fixed-point contract counts."
    ),
    input_schema=GetAccountApiUsageLevelVolumeProgressRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_account_api_usage_level_volume_progress(
    request: dict[str, Any],
) -> Any:
    GetAccountApiUsageLevelVolumeProgressRequest(**request)
    return await kalshi_client.get_account_api_usage_level_volume_progress()


@ToolRegistry.register_tool(
    name="get_live_data_by_milestone",
    description=(
        "Get live data for one milestone (GET /live_data/milestone/{milestone_id}). "
        "live_data.details.status is the preferred game-status source. A missing "
        "live_data_delayed flag does not by itself mean the data is current."
    ),
    input_schema=GetLiveDataByMilestoneRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_live_data_by_milestone(request: dict[str, Any]) -> Any:
    req = GetLiveDataByMilestoneRequest(**request)
    return await kalshi_client.get_live_data_by_milestone(
        req.milestone_id,
        _params(request, GetLiveDataByMilestoneRequest, drop=("milestone_id",)),
    )


@ToolRegistry.register_tool(
    name="get_live_data",
    description=(
        "Get live data for one milestone on the legacy typed path "
        "(GET /live_data/{type}/milestone/{milestone_id}). Prefer "
        "get_live_data_by_milestone, which does not take type."
    ),
    input_schema=GetLiveDataRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_live_data(request: dict[str, Any]) -> Any:
    req = GetLiveDataRequest(**request)
    return await kalshi_client.get_live_data(
        req.type,
        req.milestone_id,
        _params(request, GetLiveDataRequest, drop=("type", "milestone_id")),
    )


@ToolRegistry.register_tool(
    name="get_game_stats",
    description=(
        "Get play-by-play game statistics for a milestone "
        "(GET /live_data/milestone/{milestone_id}/game_stats). Supported sports: "
        "Pro Football, College Football, Pro Basketball, College Men's Basketball, "
        "College Women's Basketball, WNBA, Soccer, Pro Hockey, and Pro Baseball. "
        "Returns null for unsupported milestone types or milestones without a "
        "Sportradar ID."
    ),
    input_schema=GetGameStatsRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_game_stats(request: dict[str, Any]) -> Any:
    req = GetGameStatsRequest(**request)
    return await kalshi_client.get_game_stats(req.milestone_id)


@ToolRegistry.register_tool(
    name="get_weather_index",
    description=(
        "Get the Kalshi-computed city temperature index "
        "(GET /live_data/weather/{city}), in Fahrenheit rounded to 0.01. Gaps are "
        "minutes where the index quorum failed. last_sec cannot be combined with "
        "from or to, and from must be paired with to. The spec does not forbid "
        "passing to alone."
    ),
    input_schema=GetWeatherIndexRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_weather_index(request: dict[str, Any]) -> Any:
    req = GetWeatherIndexRequest(**request)
    params = req.model_dump(exclude_none=True, by_alias=True)
    params.pop("city")
    return await kalshi_client.get_weather_index(req.city, params)


@ToolRegistry.register_tool(
    name="get_weather_index_calibrations",
    description=(
        "Get a city's published weather-index configuration timeline "
        "(GET /live_data/weather/{city}/calibrations): the launch configuration plus "
        "every weekly offset calibration and methodology update, ascending by "
        "effective time. The timeline is append-only."
    ),
    input_schema=GetWeatherIndexCalibrationsRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_weather_index_calibrations(request: dict[str, Any]) -> Any:
    req = GetWeatherIndexCalibrationsRequest(**request)
    return await kalshi_client.get_weather_index_calibrations(req.city)


@ToolRegistry.register_tool(
    name="list_structured_targets",
    description=(
        "List structured targets (GET /structured_targets). Repeat ids to filter "
        "to specific targets (form style, exploded)."
    ),
    input_schema=ListStructuredTargetsRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_list_structured_targets(request: dict[str, Any]) -> Any:
    return await kalshi_client.list_structured_targets(
        _params(request, ListStructuredTargetsRequest)
    )


@ToolRegistry.register_tool(
    name="get_structured_target",
    description=(
        "Get one structured target by ID "
        "(GET /structured_targets/{structured_target_id})."
    ),
    input_schema=GetStructuredTargetRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_structured_target(request: dict[str, Any]) -> Any:
    req = GetStructuredTargetRequest(**request)
    return await kalshi_client.get_structured_target(req.structured_target_id)


@ToolRegistry.register_tool(
    name="get_weather_point_availability",
    description=(
        "Get which on-request weather markets can be created "
        "(GET /weather_point_markets/availability): whether creation is on, the "
        "NOAA MRMS domains a location may lie in, and the domains each offered "
        "variable may use. A variable missing from variables cannot be created. "
        "A location inside an offered domain can still be refused when it is over "
        "open water. Existing markets are unaffected."
    ),
    input_schema=GetWeatherPointAvailabilityRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_weather_point_availability(request: dict[str, Any]) -> Any:
    GetWeatherPointAvailabilityRequest(**request)
    return await kalshi_client.get_weather_point_availability()


@ToolRegistry.register_tool(
    name="get_concert_cancellation_availability",
    description=(
        "Get which on-request concert-cancellation markets can be created "
        "(GET /concert_cancellation_markets/availability): whether creation is on, "
        "the covers offered, how far ahead a show may be scheduled, and the metros "
        "whose concerts list_concerts lists. A cover missing from covers cannot be "
        "created. Pass date_from and date_to to count only the shows a listing with "
        "the same dates would return."
    ),
    input_schema=GetConcertCancellationAvailabilityRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_concert_cancellation_availability(
    request: dict[str, Any],
) -> Any:
    return await kalshi_client.get_concert_cancellation_availability(
        _params(request, GetConcertCancellationAvailabilityRequest)
    )


@ToolRegistry.register_tool(
    name="list_concerts",
    description=(
        "List a metro's upcoming concerts that a cancellation market can still be "
        "created for (GET /concert_cancellation_markets/concerts). Authenticated. "
        "50 to a page and at most 20 pages, soonest first. Each concert carries the "
        "jambase_event_id and scheduled_date that market creation takes. A ticker "
        "listed here may name a market that does not exist yet."
    ),
    input_schema=ListConcertsRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_list_concerts(request: dict[str, Any]) -> Any:
    return await kalshi_client.list_concerts(_params(request, ListConcertsRequest))


@ToolRegistry.register_tool(
    name="search_concerts",
    description=(
        "Search upcoming concerts by name across metros "
        "(GET /concert_cancellation_markets/concerts/search). Authenticated. Returns "
        "up to 50 concerts in the same shape as list_concerts. The name is matched "
        "against the acts on the bill, and may also match venues and cities. When "
        "the shared search limit is reached the API returns 429 "
        "concert_search_limit_exceeded."
    ),
    input_schema=SearchConcertsRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_search_concerts(request: dict[str, Any]) -> Any:
    return await kalshi_client.search_concerts(_params(request, SearchConcertsRequest))


@ToolRegistry.register_tool(
    name="list_incentive_programs",
    description=(
        "List incentive programs (GET /incentive_programs). Incentives are rewards "
        "for trading activity on specific markets. status and type default to all "
        "when omitted."
    ),
    input_schema=ListIncentiveProgramsRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_list_incentive_programs(request: dict[str, Any]) -> Any:
    return await kalshi_client.list_incentive_programs(
        _params(request, ListIncentiveProgramsRequest)
    )


@ToolRegistry.register_tool(
    name="get_incentive_schedules",
    description=(
        "List recurring incentive schedules (GET /incentive_schedules): what each "
        "market of a series, or of one event, can expect to earn window after "
        "window. A schedule is anticipated, not promised, unless all_markets is "
        "true. The incentives themselves are listed by list_incentive_programs."
    ),
    input_schema=GetIncentiveSchedulesRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_incentive_schedules(request: dict[str, Any]) -> Any:
    GetIncentiveSchedulesRequest(**request)
    return await kalshi_client.get_incentive_schedules()


@ToolRegistry.register_tool(
    name="get_dlp_programs",
    description=(
        "List the public Designated Liquidity Provider programs "
        "(GET /dlp_programs): programs taking bids, and programs whose DLPs "
        "are selected and whose incentive period has not ended. It carries no "
        "rates, makers or quoting requirements."
    ),
    input_schema=GetDlpProgramsRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_dlp_programs(request: dict[str, Any]) -> Any:
    GetDlpProgramsRequest(**request)
    return await kalshi_client.get_dlp_programs()


@ToolRegistry.register_tool(
    name="get_fcm_fills",
    description=(
        "FCM members only. Get fills across the authenticated FCM's subtraders "
        "(GET /fcm/fills). Direct member accounts are not this endpoint; they use "
        "get_fills."
    ),
    input_schema=GetFCMFillsRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_fcm_fills(request: dict[str, Any]) -> Any:
    return await kalshi_client.get_fcm_fills(_params(request, GetFCMFillsRequest))


@ToolRegistry.register_tool(
    name="get_fcm_orders",
    description=(
        "FCM members only. Get orders for the FCM's subtraders (GET /fcm/orders). "
        "The spec marks subtrader_id and client_order_ids optional. Its description "
        "says at least one is required unless the API key is bound to a subtrader, "
        "in which case subtrader_id defaults to that subtrader and must equal it "
        "when supplied. Supplying both returns orders matching both filters."
    ),
    input_schema=GetFCMOrdersRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_fcm_orders(request: dict[str, Any]) -> Any:
    return await kalshi_client.get_fcm_orders(_params(request, GetFCMOrdersRequest))


@ToolRegistry.register_tool(
    name="list_fcm_subtraders",
    description=(
        "FCM members only. List the authenticated FCM's event-contract subtraders, "
        "including accounts with no trades (GET /fcm/subtraders). Exchange metadata "
        "is asynchronous, so newly created accounts may not appear immediately. "
        "fcm_trading_blocked identifies the FCM's own per-subtrader restriction."
    ),
    input_schema=ListFCMSubtradersRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_list_fcm_subtraders(request: dict[str, Any]) -> Any:
    ListFCMSubtradersRequest(**request)
    return await kalshi_client.list_fcm_subtraders()


@ToolRegistry.register_tool(
    name="get_fcm_event_contract_daily_cap",
    description=(
        "FCM members only. Get one subtrader's event-contract daily premium cap and "
        "its live utilization (GET /fcm/subtraders/event_contract_daily_cap). "
        "Executed utilization resets at midnight New York time; resting and pending "
        "reservations last as long as their orders stay open. Returns 404 when no "
        "cap is configured, in which state orders placed through the subtrader's "
        "bound API keys are rejected. An API key bound to one subtrader may omit "
        "subtrader_id; if supplied it must equal the bound subtrader."
    ),
    input_schema=GetFCMEventContractDailyCapRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_fcm_event_contract_daily_cap(request: dict[str, Any]) -> Any:
    return await kalshi_client.get_fcm_event_contract_daily_cap(
        _params(request, GetFCMEventContractDailyCapRequest)
    )


@ToolRegistry.register_tool(
    name="get_fcm_subtrader_blocked_categories",
    description=(
        "FCM members only. Get the event categories an FCM has blocked for one "
        "subtrader (GET /fcm/subtraders/blocked_categories). The subtrader must "
        "belong to the requesting FCM. A subtrader with no blocks returns an empty "
        "list."
    ),
    input_schema=GetFCMSubtraderBlockedCategoriesRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_fcm_subtrader_blocked_categories(request: dict[str, Any]) -> Any:
    req = GetFCMSubtraderBlockedCategoriesRequest(**request)
    return await kalshi_client.get_fcm_subtrader_blocked_categories(req.subtrader_id)


@ToolRegistry.register_tool(
    name="get_target_balance_allocation",
    description=(
        "Get the caller's target balance allocation across exchange indexes "
        "(GET /portfolio/target_balance_allocation)."
    ),
    input_schema=GetTargetBalanceAllocationRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_target_balance_allocation(request: dict[str, Any]) -> Any:
    GetTargetBalanceAllocationRequest(**request)
    return await kalshi_client.get_target_balance_allocation()


@ToolRegistry.register_tool(
    name="get_fcm_positions",
    description=(
        "FCM members only. Get market positions for the FCM's subtraders "
        "(GET /fcm/positions). subtrader_id is optional in the spec: required "
        "unless the API key is bound to a subtrader, in which case it defaults to "
        "that subtrader and must equal it when supplied. settlement_status defaults "
        "to unsettled. count_filter is a comma-separated list; the spec does not "
        "name the fields. Direct member accounts use get_positions."
    ),
    input_schema=GetFCMPositionsRequest,
    read_only=True,
    destructive=False,
    idempotent=True,
    open_world=False,
)
async def handle_get_fcm_positions(request: dict[str, Any]) -> Any:
    return await kalshi_client.get_fcm_positions(
        _params(request, GetFCMPositionsRequest)
    )


async def handle_call_tool(
    name: str, arguments: dict[str, Any] | None = None
) -> list[types.TextContent]:
    try:
        handler = ToolRegistry.get_handler(name)
        return await handler(arguments or {})
    except Exception as exc:
        sanitized = redact_message(str(exc))
        return [types.TextContent(type="text", text=f"Error in {name}: {sanitized}")]


async def _req_list_tools(
    ctx: Any, params: types.PaginatedRequestParams | None = None
) -> types.ListToolsResult:
    return types.ListToolsResult(tools=await handle_list_tools())


async def _req_call_tool(
    ctx: Any, params: types.CallToolRequestParams
) -> types.CallToolResult:
    content = await handle_call_tool(params.name, params.arguments)
    is_error = bool(content and content[0].text.startswith(f"Error in {params.name}:"))
    return types.CallToolResult(content=cast(Any, content), is_error=is_error)


async def run_stdio() -> None:
    from fastmcp.server.context import reset_transport, set_transport

    token = set_transport("stdio")
    try:
        async with mcp._lifespan_manager():
            async with mcp_server_stdio.stdio_server() as (read_stream, write_stream):
                await server.run(
                    read_stream,
                    write_stream,
                    InitializationOptions(
                        server_name="kalshi-server",
                        server_version=__version__,
                        instructions=KALSHI_BACKGROUND_INFO,
                        capabilities=server.get_capabilities(
                            notification_options=NotificationOptions(),
                            experimental_capabilities={},
                        ),
                    ),
                )
    finally:
        reset_transport(token)


async def run_streamable_http(
    host: str = "127.0.0.1",
    port: int = 8000,
    stateless_http: bool = False,
    json_response: bool = False,
    allowed_hosts: list[str] | None = None,
    allowed_origins: list[str] | None = None,
) -> None:
    import uvicorn

    server.version = __version__
    server.instructions = KALSHI_BACKGROUND_INFO
    if allowed_hosts is None:
        allowed_hosts = [host, "localhost", f"{host}:{port}", f"localhost:{port}"]
    kwargs: dict[str, Any] = {
        "host": host,
        "port": port,
        "stateless_http": stateless_http,
        "json_response": json_response,
        "allowed_hosts": allowed_hosts,
    }
    if allowed_origins is not None:
        kwargs["allowed_origins"] = allowed_origins
    starlette_app = server.streamable_http_app(**kwargs)
    config = uvicorn.Config(
        starlette_app,
        host=host,
        port=port,
        log_level="info",
    )
    uv_server = uvicorn.Server(config)
    await uv_server.serve()


run = run_stdio


def _handle_shutdown(signum: int, frame: Any) -> None:
    """Gracefully handle SIGTERM/SIGINT from host supervisor to exit with status 0 immediately."""
    sys.exit(0)


def _apply_http_auth(
    parser: argparse.ArgumentParser, transport: str, host: str
) -> None:
    """Make sure bearer auth from the token env is on, or enforce the localhost-only bind policy.

    The module already attaches the verifier when the token env is set at import; this
    attaches it at serve time if no verifier exists yet. A token that is empty after
    ``.strip()`` counts as unset. With no token, a bind to any host other than 127.0.0.1,
    ::1 or localhost exits through ``parser.error`` (code 2) unless
    ``KALSHI_MCP_ALLOW_UNAUTHENTICATED_BIND`` opts in. Messages never include the token.
    """
    log = logging.getLogger(__name__)
    auth_token = read_auth_token()
    if auth_token:
        if not isinstance(mcp.auth, SharedTokenVerifier):
            mcp.auth = SharedTokenVerifier(auth_token)
        log.info("Bearer token authentication is on for the %s transport", transport)
        return
    if not is_localhost(host):
        if not allow_unauthenticated_bind():
            parser.error(
                f"refusing to serve {transport} on non-localhost host {host!r} without "
                f"authentication: set {AUTH_TOKEN_ENV}, bind to 127.0.0.1, ::1 or localhost, "
                f"or set {ALLOW_UNAUTHENTICATED_BIND_ENV}=1 to accept an unauthenticated bind"
            )
        log.warning(
            "%s is set: serving %s on non-localhost host %r without authentication.",
            ALLOW_UNAUTHENTICATED_BIND_ENV,
            transport,
            host,
        )
    log.warning(
        "%s is not set, so MCP requests on the %s transport are not authenticated.",
        AUTH_TOKEN_ENV,
        transport,
    )


def main() -> None:
    signal.signal(signal.SIGTERM, _handle_shutdown)
    signal.signal(signal.SIGINT, _handle_shutdown)

    parser = argparse.ArgumentParser(description="Kalshi MCP Server (Spec 2026-07-28)")
    parser.add_argument(
        "--transport",
        choices=["stdio", "streamable-http"],
        default="stdio",
        help="Transport protocol: 'stdio' (default) or 'streamable-http'.",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Host for streamable-http (default: 127.0.0.1).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8000,
        help="Port for streamable-http (default: 8000).",
    )
    parser.add_argument(
        "--stateless",
        action="store_true",
        default=settings.KALSHI_MCP_STATELESS_HTTP,
        help=(
            "Run Streamable HTTP in stateless mode "
            "(fresh connection per request, no Mcp-Session-Id)."
        ),
    )
    parser.add_argument(
        "--json-response",
        action="store_true",
        default=settings.KALSHI_MCP_JSON_RESPONSE,
        help="Return direct JSON responses instead of SSE text/event-stream over Streamable HTTP.",
    )
    parser.add_argument(
        "--profile",
        choices=sorted(PROFILES),
        default=settings.KALSHI_MCP_PROFILE,
        help=(
            "Server profile (default 'full'): full, readonly, markets, portfolio. "
            "'full' is every tool. 'readonly' keeps tools annotated "
            "readOnlyHint=True. 'markets' and 'portfolio' are job allowlists."
        ),
    )
    parser.add_argument(
        "--enable-tool-search",
        action="store_true",
        default=settings.KALSHI_MCP_ENABLE_TOOL_SEARCH,
        help=(
            "Enable Tool Search on profile=full only "
            "(replaces tools/list with search_tools + call_tool)."
        ),
    )
    parser.add_argument(
        "--tool-search-backend",
        choices=["regex", "bm25"],
        default=settings.KALSHI_MCP_TOOL_SEARCH_BACKEND,
        help="Tool Search backend: 'regex' (default) or 'bm25'.",
    )
    parser.add_argument(
        "--enable-code-mode",
        action="store_true",
        default=settings.KALSHI_MCP_ENABLE_CODE_MODE,
        help=(
            "Enable Code Mode on profile=full only (search, get_schema, execute). "
            "Mutually exclusive with --enable-tool-search."
        ),
    )
    parser.add_argument(
        "--allowed-host",
        action="append",
        default=[],
        help="Allowed host header for DNS rebinding protection (can be repeated).",
    )
    parser.add_argument(
        "--allowed-origin",
        action="append",
        default=[],
        help="Allowed origin header for CORS/CSRF protection (can be repeated).",
    )
    args, _ = parser.parse_known_args()

    global mcp, server, streamable_http_app
    if (
        args.profile != settings.KALSHI_MCP_PROFILE
        or args.enable_tool_search != settings.KALSHI_MCP_ENABLE_TOOL_SEARCH
        or args.enable_code_mode != settings.KALSHI_MCP_ENABLE_CODE_MODE
        or args.tool_search_backend != settings.KALSHI_MCP_TOOL_SEARCH_BACKEND
    ):
        mcp = create_server(
            profile=args.profile,
            enable_tool_search=args.enable_tool_search,
            enable_code_mode=args.enable_code_mode,
            tool_search_backend=args.tool_search_backend,
        )
        server = mcp
        streamable_http_app = mcp.streamable_http_app

    if args.transport != "streamable-http":
        if args.stateless:
            logging.getLogger(__name__).warning(
                "--stateless flag is only applicable to 'streamable-http' transport."
            )
        if args.json_response:
            logging.getLogger(__name__).warning(
                "--json-response flag is only applicable to 'streamable-http' transport."
            )

    if args.transport == "streamable-http":
        if args.host in ("0.0.0.0", "::") and not args.allowed_host:
            parser.error("--allowed-host is required when binding to a wildcard host")
        if any(h.strip() == "*" for h in args.allowed_host):
            parser.error(
                "Wildcard '*' is not permitted in --allowed-host; specify explicit hostnames."
            )
        _apply_http_auth(parser, args.transport, args.host)
        http_kwargs: dict[str, Any] = {
            "host": args.host,
            "port": args.port,
            "stateless_http": args.stateless,
            "json_response": args.json_response,
        }
        if args.allowed_host or args.allowed_origin:
            hosts = [
                args.host,
                "localhost",
                f"{args.host}:{args.port}",
                f"localhost:{args.port}",
            ] + args.allowed_host
            http_kwargs["allowed_hosts"] = hosts
            if args.allowed_origin:
                http_kwargs["allowed_origins"] = args.allowed_origin
        asyncio.run(run_streamable_http(**http_kwargs))
    else:
        asyncio.run(run())


# Settings are read at import. The default (full, discovery off) adds nothing,
# so the served catalog stays the 103 tools registered above.
_apply_discovery(
    mcp,
    profile=settings.KALSHI_MCP_PROFILE,
    enable_tool_search=settings.KALSHI_MCP_ENABLE_TOOL_SEARCH,
    enable_code_mode=settings.KALSHI_MCP_ENABLE_CODE_MODE,
    tool_search_backend=settings.KALSHI_MCP_TOOL_SEARCH_BACKEND,
)


if __name__ == "__main__":  # pragma: no cover
    main()
