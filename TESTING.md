# 🧪 Testing & Verification Guide

This document details the test harness, mock fixtures, assertion conventions, and verification workflows for `mcp-server-kalshi`.

---

## 🎯 Coverage & Safety Invariants

- **100.0% Target Coverage**: Every statement and branch in `src/mcp_server_kalshi/` is verified under `pytest --cov --cov-fail-under=100`.
- **Zero Real-Money Risk**: All unit test suites run offline against deterministic mock HTTP transports without making live external network calls.
- **Strict Typing**: All tests and implementation code are validated under `mypy --strict`.

---

## 🚀 Running Tests Locally

### Quick Execution
```bash
uv run pytest -v
```

### Full Coverage with Missing Lines
```bash
uv run pytest --cov=src/mcp_server_kalshi --cov-report=term-missing --cov-fail-under=100
```

### Live Tests (`live` marker)

`tests/test_live.py` is marked `live` and calls the real Kalshi API; the default run deselects it (`-m 'not live'`). The public sweep needs no keys: with `KALSHI_API_KEY_ID` and a private key set it checks real authenticated payloads, and without them it checks the auth error. Items marked `live(authenticated=True)` skip when the key id or private key is missing.

Read-only production run:

```bash
KALSHI_ENV=prod KALSHI_READONLY=1 FASTMCP_CHECK_FOR_UPDATES=off uv run pytest tests/test_live.py -m live -p no:cacheprovider -v
```

- `-m` must be exactly `live`. `tests/conftest.py` treats any other marker expression (for example `-m "live and not slow"`) as an offline run and clears every `KALSHI_*` variable, `KALSHI_READONLY` included, before the server loads.
- The live test fails before its first call if it targets production without `KALSHI_READONLY=1`. Write tools are not listed in read-only mode, so no order is placed or changed.
- `get_order_queue_positions` with no filter must return a validation error; the read with `market_tickers` must succeed.
- A pass means no tool is FAIL. Each tool returns a payload or one of these: a 403 with `permission_denied` for a tool in `PERMISSION_DENIED_OK`; for a tool in `REQUIRES_ARGS_SCHEMA_VALIDATED`, a local validation error naming exactly its required fields with no request sent; or a 400/404 where the test already allows one. `list_quotes` is called with `user_filter=self` and returns the caller's quotes (an empty list on the December 7, 2026 production run). Kalshi no longer answers it with the 403 `Either_creator_user_id_or_rfq_creator_user_id_must_be_filled.`; the sweep still tolerates only that exact code and logs it as a gap between the server and the spec if it returns. A tool fed discovered args is `SKIP` when discovery finds nothing usable; that is reported, not counted as a pass.

---

## 📁 Test Suite Structure

| File | Purpose & Scope |
| :--- | :--- |
| [`tests/test_auth.py`](tests/test_auth.py) | RSA key loading, PSS SHA-256 header generation, signature verification. |
| [`tests/test_base_client.py`](tests/test_base_client.py) | HTTP lifecycle, header injection, async context managers, error trapping. |
| [`tests/test_client_endpoints.py`](tests/test_client_endpoints.py) | Wire tests for Kalshi API client methods (paths, query params, auth headers) against mock transports. |
| [`tests/test_config.py`](tests/test_config.py) | Environment detection (`demo` vs `prod`), base URL derivation, caching. |
| [`tests/test_errors.py`](tests/test_errors.py) | Credential scrubbing (`redact_secrets`) for RSA keys and tokens, and `KalshiAPIError`. |
| [`tests/test_redaction_house.py`](tests/test_redaction_house.py) | Template v1.6.0 house redaction rules (whole-value masking), ported with the template's tests. |
| [`tests/test_redaction_probes.py`](tests/test_redaction_probes.py) | Kalshi redaction extras, timing probes, and real `tools/call` error paths with a number, list and dict under credential keys. |
| [`tests/test_http_auth.py`](tests/test_http_auth.py) | `KALSHI_MCP_AUTH_TOKEN` bearer auth on every HTTP entry point and the non-localhost bind policy. |
| [`tests/test_handlers.py`](tests/test_handlers.py) | Tool registry completeness and handler dispatch. |
| [`tests/test_orders.py`](tests/test_orders.py) | Kalshi V2 YES-leg order pricing translation (cents $\to$ book ask/bid). |
| [`tests/test_pdf.py`](tests/test_pdf.py) | Rules PDF downloading, fallback parsing, text extraction. |
| [`tests/test_schemas.py`](tests/test_schemas.py) | Pydantic $\to$ MCP schema transformation and enum `$ref` inlining. |
| [`tests/test_server_comprehensive.py`](tests/test_server_comprehensive.py) | End-to-end tool execution, `confirm: bool` simulation previews, and readonly mode. |

---

## 🛡️ Verification Scripts

```bash
# Verify all 100 MCP tool contracts and MCP 2.0 annotations
uv run python scripts/check_tool_contract.py

# Verify parity against live Kalshi OpenAPI documentation
uv run python scripts/check_openapi_drift.py

# Packaged stdio smoke test (local wheel or git; this fork is not on public PyPI)
uv run python -m build
uv run python scripts/smoke_test_uvx.py -- uvx --from dist/mcp_server_kalshi-*.whl mcp-server-kalshi
```
