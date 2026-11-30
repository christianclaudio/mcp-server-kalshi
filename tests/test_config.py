"""Tests for Settings: URL resolution, prod/demo detection, credentials, and caching.

Settings are constructed with ``_env_file=None`` so the developer's real ``.env`` never leaks
into assertions.
"""

import pytest
from pydantic import ValidationError

from mcp_server_kalshi.config import Settings, get_settings


def _settings(**kwargs) -> Settings:
    return Settings(_env_file=None, **kwargs)


def test_rest_base_url_derived_from_env():
    assert _settings(KALSHI_ENV="demo").rest_base_url == (
        "https://demo-api.kalshi.co/trade-api/v2"
    )
    assert _settings(KALSHI_ENV="prod").rest_base_url == (
        "https://api.elections.kalshi.com/trade-api/v2"
    )


def test_base_url_override_wins_and_is_stripped():
    s = _settings(BASE_URL="https://demo-api.kalshi.co/trade-api/v2/")
    assert s.BASE_URL == "https://demo-api.kalshi.co/trade-api/v2"
    assert s.rest_base_url == "https://demo-api.kalshi.co/trade-api/v2"


def test_blank_base_url_falls_back_to_env():
    s = _settings(BASE_URL="   ", KALSHI_ENV="prod")
    assert s.BASE_URL is None
    assert s.is_production is True
    assert s.rest_base_url == "https://api.elections.kalshi.com/trade-api/v2"


def test_base_url_rejects_unexpected_private_and_non_https():
    with pytest.raises(ValidationError, match="not allowlisted"):
        _settings(BASE_URL="https://proxy.internal/trade-api/v2/")
    with pytest.raises(ValidationError, match="blocked"):
        _settings(BASE_URL="https://169.254.169.254/trade-api/v2")
    with pytest.raises(ValidationError, match="https is required"):
        _settings(BASE_URL="http://demo-api.kalshi.co/trade-api/v2")


def test_is_production_from_env():
    assert _settings(KALSHI_ENV="prod").is_production is True
    assert _settings(KALSHI_ENV="demo").is_production is False


def test_is_production_uses_demo_heuristic_on_override():
    # An explicit override URL containing "demo" is treated as non-prod even without KALSHI_ENV.
    assert (
        _settings(BASE_URL="https://demo-api.kalshi.co/trade-api/v2").is_production
        is False
    )
    assert (
        _settings(
            BASE_URL="https://api.elections.kalshi.com/trade-api/v2"
        ).is_production
        is True
    )


def test_env_label():
    assert _settings(KALSHI_ENV="prod").env_label == "PROD (real money)"
    assert _settings(KALSHI_ENV="demo").env_label == "DEMO (sandbox)"


def test_has_credentials_and_api_key_value():
    none = _settings()
    assert none.has_credentials is False
    assert none.api_key_value() is None

    both = _settings(KALSHI_API_KEY="key-id", KALSHI_PRIVATE_KEY_PATH="/tmp/k.pem")
    assert both.has_credentials is True
    assert both.api_key_value() == "key-id"

    both_alias = _settings(
        KALSHI_API_KEY_ID="alias-key-id", KALSHI_PRIVATE_KEY_PATH="/tmp/k.pem"
    )
    assert both_alias.has_credentials is True
    assert both_alias.api_key_value() == "alias-key-id"

    partial = _settings(KALSHI_API_KEY="key-id")
    assert partial.has_credentials is False


def test_ws_base_url_and_readonly():
    s = _settings(KALSHI_ENV="demo", KALSHI_READONLY=True)
    assert s.ws_base_url == "wss://demo-api.kalshi.co/trade-api/ws/v2"
    assert s.KALSHI_READONLY is True

    s_prod = _settings(KALSHI_ENV="prod")
    assert s_prod.ws_base_url == "wss://api.elections.kalshi.com/trade-api/ws/v2"


def test_get_settings_is_cached():
    assert get_settings() is get_settings()


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, "demo"),
        ("", "demo"),
        ("  ", "demo"),
        ("PROD", "prod"),
        (" prod ", "prod"),
    ],
)
def test_kalshi_env_is_trimmed_and_lowercased_with_blank_as_demo(
    monkeypatch: pytest.MonkeyPatch, raw: str | None, expected: str
) -> None:
    if raw is None:
        monkeypatch.delenv("KALSHI_ENV", raising=False)
    else:
        monkeypatch.setenv("KALSHI_ENV", raw)
    assert _settings().KALSHI_ENV == expected


@pytest.mark.parametrize("raw", ["staging", "production", 1])
def test_kalshi_env_refuses_anything_but_demo_or_prod(
    monkeypatch: pytest.MonkeyPatch, raw: object
) -> None:
    if isinstance(raw, str):
        monkeypatch.setenv("KALSHI_ENV", raw)
        kwargs: dict[str, object] = {}
    else:
        kwargs = {"KALSHI_ENV": raw}
    with pytest.raises(ValidationError, match="KALSHI_ENV must be demo or prod"):
        _settings(**kwargs)
