"""The bounded retry on git-host REST reads, driven through both request paths
(github_client.request_json and git_host_api.request) with a fake opener and an
injected sleep, so no test waits for real."""

from __future__ import annotations

import io
import urllib.error

import pytest
import yaml

from clagentic_loadout.transport import git_host_api, github_client, provider_config, read_retry

GITHUB_URL = "https://api.github.com/repos/o/r/pulls?state=open"
HOST_BASE = "https://git.example.test"
HOST_PATH = "/api/v1/repos/o/r/pulls?state=open"
SHOWN_PATH = {"github": "/repos/o/r/pulls", "host": "/api/v1/repos/o/r/pulls"}

RESET = urllib.error.URLError(ConnectionResetError("reset by peer"))
TIMEOUT = TimeoutError("timed out")
REFUSED = urllib.error.URLError(ConnectionRefusedError("refused"))
NO_CONFIG = object()
ERROR = "error"


class _Resp:
    status = 200
    headers: dict = {}

    def read(self):
        return b"{}"

    def getcode(self):
        return 200

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _Opener:
    """Plays `script` in order, repeating its last step; an int >= 300 is an
    HTTP error status, an exception is raised, 200 is a response."""

    def __init__(self, script):
        self.script = script
        self.calls = 0

    def __call__(self, req, timeout=None):
        step = self.script[min(self.calls, len(self.script) - 1)]
        self.calls += 1
        if isinstance(step, BaseException):
            raise step
        if step >= 300:
            raise urllib.error.HTTPError(req.full_url, step, "err", {}, io.BytesIO(b"{}"))
        return _Resp()


def _call_github(method, opener, sleep):
    payload = {} if method not in ("GET", "HEAD") else None
    return github_client.request_json(method, GITHUB_URL, "tok", payload, opener=opener, sleep=sleep)[0]


def _call_host(method, opener, sleep):
    body = b"{}" if method not in ("GET", "HEAD") else None
    return git_host_api.request(
        HOST_BASE, method, HOST_PATH, "tok", body_bytes=body, opener=opener, sleep=sleep
    )[0]


CALLERS = {"github": _call_github, "host": _call_host}

# id, method, script, env, config, calls, outcome (status or ERROR), sleeps
ROWS = [
    ("get-500-then-200", "GET", [500, 200], None, NO_CONFIG, 2, 200, [1.0]),
    ("get-500-every-attempt", "GET", [500], None, NO_CONFIG, 4, 500, [1.0, 2.0, 4.0]),
    ("get-502-503-504-then-200", "GET", [502, 503, 504, 200], None, NO_CONFIG, 4, 200, [1.0, 2.0, 4.0]),
    ("get-reset-then-timeout-then-200", "GET", [RESET, TIMEOUT, 200], None, NO_CONFIG, 3, 200, [1.0, 2.0]),
    ("get-reset-every-attempt", "GET", [RESET], None, NO_CONFIG, 4, ERROR, [1.0, 2.0, 4.0]),
    ("get-refused-not-retried", "GET", [REFUSED], None, NO_CONFIG, 1, ERROR, []),
    ("get-404-not-retried", "GET", [404], None, NO_CONFIG, 1, 404, []),
    ("get-redirect-not-retried", "GET", [302], None, NO_CONFIG, 1, "either", []),
    ("head-502-then-200", "HEAD", [502, 200], None, NO_CONFIG, 2, 200, [1.0]),
    ("post-500-sent-once", "POST", [500, 200], None, NO_CONFIG, 1, "either", []),
    ("put-500-sent-once", "PUT", [500, 200], None, NO_CONFIG, 1, "either", []),
    ("delete-reset-sent-once", "DELETE", [RESET, 200], None, NO_CONFIG, 1, ERROR, []),
    ("env-0-disables", "GET", [500, 200], "0", NO_CONFIG, 1, 500, []),
    ("env-2-bounds", "GET", [500], "2", NO_CONFIG, 3, 500, [1.0, 2.0]),
    ("env-5-reuses-last-wait", "GET", [500], "5", NO_CONFIG, 6, 500, [1.0, 2.0, 4.0, 4.0, 4.0]),
    ("config-1-bounds", "GET", [500], None, 1, 2, 500, [1.0]),
    ("config-string-bounds", "GET", [500], None, "1", 2, 500, [1.0]),
    ("env-wins-over-config", "GET", [500], "0", 3, 1, 500, []),
    ("env-blank-is-unset", "GET", [500], "  ", NO_CONFIG, 4, 500, [1.0, 2.0, 4.0]),
    ("env-malformed", "GET", [500, 200], "many", NO_CONFIG, 0, ERROR, []),
    ("env-negative", "GET", [500, 200], "-1", NO_CONFIG, 0, ERROR, []),
    ("config-malformed", "GET", [500, 200], None, "soon", 0, ERROR, []),
    ("config-bool", "GET", [500, 200], None, True, 0, ERROR, []),
]


def _isolate(monkeypatch, tmp_path, env, config):
    """Give a row its own env and its own user config root, so neither the
    runner's environment nor a real user config changes the result."""
    monkeypatch.delenv(read_retry.RETRIES_ENV_VAR, raising=False)
    if env is not None:
        monkeypatch.setenv(read_retry.RETRIES_ENV_VAR, env)
    if config is not NO_CONFIG:
        (tmp_path / "config.yaml").write_text(
            yaml.safe_dump({read_retry.RETRIES_CONFIG_SECTION: {read_retry.RETRIES_CONFIG_KEY: config}}),
            encoding="utf-8",
        )
    monkeypatch.setattr(provider_config, "DEFAULT_USER_CONFIG_ROOT", tmp_path)


def test_ambient_env_does_not_leak_into_a_no_config_row(monkeypatch, tmp_path):
    monkeypatch.setenv(read_retry.RETRIES_ENV_VAR, "0")
    _isolate(monkeypatch, tmp_path, None, NO_CONFIG)
    assert read_retry.resolve_retries() == read_retry.DEFAULT_RETRIES


@pytest.mark.parametrize("caller", sorted(CALLERS))
@pytest.mark.parametrize(
    "row", ROWS, ids=[row[0] for row in ROWS]
)
def test_read_retry_table(row, caller, monkeypatch, tmp_path, capsys):
    _id, method, script, env, config, calls, outcome, sleeps = row
    _isolate(monkeypatch, tmp_path, env, config)

    opener = _Opener(script)
    waits: list[float] = []
    error = None
    status = None
    try:
        status = CALLERS[caller](method, opener, waits.append)
    except (OSError, git_host_api.GitHostApiError, read_retry.InvalidReadRetriesError) as exc:
        error = exc

    assert opener.calls == calls
    assert waits == sleeps
    if outcome == ERROR:
        assert error is not None
    elif outcome != "either":
        assert error is None and status == outcome

    retry_lines = [line for line in capsys.readouterr().err.splitlines() if line.startswith("retrying")]
    assert len(retry_lines) == len(sleeps)
    for number, line in enumerate(retry_lines, start=1):
        assert f"{method} {SHOWN_PATH[caller]} " in line
        assert "state=open" not in line
        assert f"attempt {number + 1}" in line

    if outcome == ERROR and calls == 0:
        text = str(error)
        value = str(env if env is not None else config)
        source = read_retry.RETRIES_ENV_VAR if env is not None else read_retry.RETRIES_CONFIG_KEY
        assert value in text and source in text
