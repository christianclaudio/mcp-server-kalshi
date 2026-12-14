"""Uncovered-endpoint baseline for the drift monitor, with small synthetic specs.

Spec endpoints the client does not call must be listed in
scripts/drift_uncovered_baseline.txt, or `--fail-on-new-uncovered` fails the run. Offline: every
spec here is a local file, so nothing is fetched.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts import check_openapi_drift as drift

ROOT = Path(__file__).resolve().parent.parent
BASELINE = ROOT / "scripts" / "drift_uncovered_baseline.txt"

_CLIENT = """
class Client:
    async def covered(self):
        return await self.get("/covered")

    async def by_id(self, ticker):
        return await self.get(f"/things/{ticker}")
"""

_WRONG_METHOD = """
    async def wrong(self):
        return await self.get("/not-in-spec")
"""
_WRONG_CLIENT = _CLIENT + _WRONG_METHOD

_DEP_PARAM_METHOD = """
    async def dep(self):
        return await self.get("/covered", params={"old": 1})
"""
_DEP_PARAM_CLIENT = _CLIENT + _DEP_PARAM_METHOD


def _spec(*extra: tuple[str, str]) -> dict[str, Any]:
    paths: dict[str, Any] = {
        "/covered": {"get": {}},
        "/things/{ticker}": {"get": {}},
    }
    for method, path in extra:
        paths.setdefault(path, {})[method.lower()] = {}
    return {"info": {"version": "9.9.9"}, "paths": paths}


def _run(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    *,
    spec: dict[str, Any],
    client_src: str = _CLIENT,
    baseline: str | None = "",
    flag: bool = True,
) -> tuple[int, str]:
    spec_file = tmp_path / "spec.json"
    spec_file.write_text(json.dumps(spec), encoding="utf-8")
    client_file = tmp_path / "client.py"
    client_file.write_text(client_src, encoding="utf-8")
    allowlist = tmp_path / "allow.txt"
    allowlist.write_text("", encoding="utf-8")
    baseline_file = tmp_path / "baseline.txt"
    if baseline is not None:
        baseline_file.write_text(baseline, encoding="utf-8")
    code = drift.check_drift(
        local_spec=spec_file,
        allowlist_path=allowlist,
        client_path=client_file,
        fail_on_new_uncovered=flag,
        uncovered_baseline_path=baseline_file,
    )
    return code, capsys.readouterr().out


# ---- The committed baseline ----------------------------------------------------------


def test_committed_baseline_is_valid() -> None:
    entries = drift.load_uncovered_baseline(BASELINE)
    assert entries is not None
    assert len(entries) == 52
    tags = [tag for _method, _path, tag, _reason in entries]
    assert tags.count("deprecated") == 4
    assert tags.count("excluded") == 12
    assert tags.count("gap") == 36
    assert all(reason for _m, _p, _t, reason in entries)


def test_committed_baseline_lists_nothing_the_client_calls() -> None:
    """A line for an endpoint the client now calls is stale and must be removed."""
    entries = drift.load_uncovered_baseline(BASELINE)
    assert entries is not None
    called = {
        (c.method, c.normalized_path)
        for c in drift.extract_client_calls(drift.CLIENT_PATH)
    }
    baselined = {(method, path) for method, path, _tag, _reason in entries}
    assert baselined & called == set()


def test_committed_baseline_has_a_header_with_the_spec_version() -> None:
    lines = BASELINE.read_text(encoding="utf-8").splitlines()
    assert lines[0].startswith("#")
    assert "3.40.0" in "\n".join(line for line in lines if line.startswith("#"))


def test_real_client_and_baseline_scan_clean(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A spec made of the real client's calls plus the baseline has nothing new or stale."""
    entries = drift.load_uncovered_baseline(BASELINE)
    assert entries is not None
    keys = {(m, p) for m, p, _t, _r in entries}
    keys |= {
        (c.method, c.normalized_path)
        for c in drift.extract_client_calls(drift.CLIENT_PATH)
    }
    paths: dict[str, Any] = {}
    for method, path in keys:
        paths.setdefault(path.replace("{}", "{id}"), {})[method.lower()] = {}
    spec_file = tmp_path / "spec.json"
    spec_file.write_text(json.dumps({"paths": paths}), encoding="utf-8")
    assert drift.main(["--fail-on-new-uncovered", "--local-spec", str(spec_file)]) == 0
    out = capsys.readouterr().out
    assert "❌" not in out
    assert "Baseline entry is now covered" not in out
    assert "No new uncovered endpoints" in out


# ---- The loader ----------------------------------------------------------------------


def test_loader_skips_blank_and_comment_lines(tmp_path: Path) -> None:
    path = tmp_path / "baseline.txt"
    path.write_text(
        "# header\n"
        "\n"
        "   \n"
        "  # indented comment\n"
        "get /things/{id}  # gap: no tool yet\n"
        "DELETE /api_keys/{}  # deprecated: gone soon\n",
        encoding="utf-8",
    )
    assert drift.load_uncovered_baseline(path) == [
        ("GET", "/things/{}", "gap", "no tool yet"),
        ("DELETE", "/api_keys/{}", "deprecated", "gone soon"),
    ]


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ("GET /x  # nope: not a tag\n", "unknown tag 'nope'"),
        ("GET /x  # gap:\n", "empty reason"),
        ("GET /x  # gap: one\nGET /x/  # gap: two\n", "repeats GET /x"),
        ("GET /x\n", "'# tag: reason' comment"),
        ("GET /x  # no colon here\n", "'# tag: reason' comment"),
        ("FETCH /x  # gap: bad method\n", "METHOD and a path"),
        ("GET  # gap: no path\n", "METHOD and a path"),
    ],
)
def test_loader_rejects_a_bad_line(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    text: str,
    problem: str,
) -> None:
    path = tmp_path / "baseline.txt"
    path.write_text(text, encoding="utf-8")
    assert drift.load_uncovered_baseline(path) is None
    assert problem in capsys.readouterr().out


# ---- The gate ------------------------------------------------------------------------


def test_flag_fails_until_the_endpoint_is_baselined(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    spec = _spec(("POST", "/extra"))
    code, out = _run(tmp_path, capsys, spec=spec)
    assert code == 1
    assert "❌ New uncovered endpoints: 1" in out
    assert "POST /extra" in out.split("new uncovered endpoint(s)")[-1]
    assert "[!] OpenAPI drift check FAILED." in out
    assert "Drift / Deprecation Error" not in out

    code, out = _run(
        tmp_path, capsys, spec=spec, baseline="POST /extra  # gap: no tool yet\n"
    )
    assert code == 0
    assert "❌" not in out
    assert "No new uncovered endpoints" in out
    assert "POST /extra" in out  # still listed as uncovered, for information


def test_without_the_flag_uncovered_is_informational(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out = _run(
        tmp_path, capsys, spec=_spec(("POST", "/extra")), baseline=None, flag=False
    )
    assert code == 0
    assert "1 endpoint(s) in SPEC but not in client (uncovered)" in out
    assert "❌" not in out


def test_stale_baseline_line_warns_and_does_not_fail(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    baseline = (
        "GET /covered  # gap: now covered by the client\n"
        "GET /gone  # gap: no longer in the spec\n"
    )
    code, out = _run(tmp_path, capsys, spec=_spec(), baseline=baseline)
    assert code == 0
    assert "Baseline entry is now covered or no longer in the spec: GET /covered" in out
    assert "Baseline entry is now covered or no longer in the spec: GET /gone" in out
    assert "❌" not in out


def test_uncovered_endpoint_matches_with_any_parameter_name(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    spec = _spec(("DELETE", "/extra/{some_id}"))
    code, out = _run(
        tmp_path, capsys, spec=spec, baseline="DELETE /extra/{}  # gap: no tool yet\n"
    )
    assert code == 0
    assert "Baseline entry is now covered" not in out


def test_clean_scan_exits_0_with_no_failure_lines(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out = _run(tmp_path, capsys, spec=_spec())
    assert code == 0
    assert "❌" not in out
    assert "FAILED" not in out
    assert "Spec version: 9.9.9" in out


def test_spec_version_is_unknown_without_info(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    spec = _spec()
    del spec["info"]
    _code, out = _run(tmp_path, capsys, spec=spec, flag=False)
    assert "Spec version: unknown" in out


# ---- One summary per failure kind ----------------------------------------------------


def test_wrong_path_only_has_no_new_uncovered_lines(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out = _run(tmp_path, capsys, spec=_spec(), client_src=_WRONG_CLIENT)
    assert code == 1
    assert "1 Drift / Deprecation Error(s) detected" in out
    assert "Client calls unknown endpoint: GET /not-in-spec" in out
    assert "New uncovered endpoints" not in out
    assert "[!] OpenAPI drift check FAILED." in out


def test_deprecated_parameter_only_has_no_new_uncovered_lines(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    spec = _spec()
    spec["paths"]["/covered"] = {
        "get": {"parameters": [{"name": "old", "in": "query", "deprecated": True}]}
    }
    code, out = _run(tmp_path, capsys, spec=spec, client_src=_DEP_PARAM_CLIENT)
    assert code == 1
    assert "Client passes DEPRECATED parameter 'old'" in out
    assert "New uncovered endpoints" not in out


def test_wrong_path_and_new_uncovered_report_both(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out = _run(
        tmp_path,
        capsys,
        spec=_spec(("POST", "/extra")),
        client_src=_WRONG_CLIENT,
    )
    assert code == 1
    assert "1 Drift / Deprecation Error(s) detected" in out
    assert "Client calls unknown endpoint: GET /not-in-spec" in out
    assert "❌ New uncovered endpoints: 1" in out
    assert out.count("[!] OpenAPI drift check FAILED.") == 1


# ---- A bad baseline exits 2 and says so ------------------------------------------------


@pytest.mark.parametrize(
    "baseline",
    ["GET /x  # nope: bad tag\n", "GET /x  # gap:\n", "GET /x\n", None],
)
def test_bad_baseline_exits_2_before_the_scan(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], baseline: str | None
) -> None:
    code, out = _run(tmp_path, capsys, spec=_spec(), baseline=baseline)
    assert code == 2
    assert "Invalid uncovered baseline" in out
    assert "[!] Uncovered baseline is invalid; the drift scan did not run." in out
    assert "Loading local spec" not in out
    assert "failed before finishing" not in out


@pytest.mark.parametrize("kind", ["not utf-8", "directory"])
def test_unreadable_baseline_exits_2_before_the_scan(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], kind: str
) -> None:
    baseline_file = tmp_path / "baseline.txt"
    if kind == "directory":
        baseline_file.mkdir()
    else:
        baseline_file.write_bytes(b"GET /x  # gap: caf\xe9\n")
    code, out = _run(tmp_path, capsys, spec=_spec(), baseline=None)
    assert code == 2
    assert "[!] Invalid uncovered baseline: baseline.txt could not be read (" in out
    assert "[!] Uncovered baseline is invalid; the drift scan did not run." in out
    assert "Loading local spec" not in out


def test_bad_baseline_is_ignored_without_the_flag(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _out = _run(
        tmp_path, capsys, spec=_spec(), baseline="not a baseline", flag=False
    )
    assert code == 0


def test_main_reads_the_flags(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    spec_file = tmp_path / "spec.json"
    spec_file.write_text(json.dumps(_spec()), encoding="utf-8")
    bad = tmp_path / "bad.txt"
    bad.write_text("GET /x  # nope: bad tag\n", encoding="utf-8")
    argv = ["--local-spec", str(spec_file), "--uncovered-baseline", str(bad)]
    assert drift.main([*argv, "--fail-on-new-uncovered"]) == 2
    assert "Uncovered baseline is invalid" in capsys.readouterr().out
