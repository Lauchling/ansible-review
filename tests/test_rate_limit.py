#!/usr/bin/env python3
"""Tests for HTTP 429 rate-limit retry behavior.

The review client (llm_call) and the endpoint probe (probe_endpoint) must retry
a 429 response with bounded exponential backoff, honor a Retry-After header when
present, and keep persistent failures bounded (exit 2 / kind='server') instead
of looping forever or giving up after a single request.

Covers:
  - _retry_after_seconds / _backoff_delay helpers (bounded exponential + caps)
  - llm_call: 429 then success; persistent 429; Retry-After honored; retries=0
  - probe_endpoint: 429 then success; persistent 429; Retry-After; retries=0
  - the 5xx path still retries through the same backoff helper

Run:  python3 tests/test_rate_limit.py
"""
import contextlib
import io
import json
import sys
import time
import urllib.error
import urllib.request
from email.message import Message
from email.utils import format_datetime
from pathlib import Path

TOOL = str(Path(__file__).resolve().parent.parent / "ansible_review.py")
RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, cond, detail))
    print(f"{'PASS' if cond else 'FAIL'}: {name}" + (f" — {detail}" if not cond and detail else ""))


def load_tool():
    import importlib.util
    spec = importlib.util.spec_from_file_location("ar_under_test", TOOL)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load tool module from {TOOL}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# Fixtures / mocks (localhost only — never touches a cluster)
# ---------------------------------------------------------------------------

SUCCESS_LLM = json.dumps({"choices": [{"message": {"role": "assistant", "content": "hello"}}]}).encode()
SUCCESS_PROBE = json.dumps({"choices": [{"message": {"content": "pong"}}]}).encode()


def make_cfg(retries=2, **extra):
    cfg = {
        "endpoint": "http://127.0.0.1:9/v1",
        "model": "test-model",
        "api_key": "***",
        "retries": retries,
    }
    cfg.update(extra)
    return cfg


def http_error(code, retry_after=None, body=b'{"error": "rate limited"}'):
    """Build a real urllib HTTPError with optional Retry-After header."""
    hdrs = Message()
    hdrs["Content-Type"] = "application/json"
    if retry_after is not None:
        hdrs["Retry-After"] = str(retry_after)
    return urllib.error.HTTPError(
        "http://127.0.0.1:9/v1/chat/completions", code, "err", hdrs, io.BytesIO(body))


class FakeResp:
    """Minimal context-managed HTTP response for the mocked urlopen."""

    def __init__(self, data, status=200):
        self._data = data if isinstance(data, bytes) else data.encode("utf-8")
        self.status = status

    def read(self):
        return self._data

    def getcode(self):
        return self.status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeUrlopen:
    """Scripted urlopen: raises the scripted exception or returns the response."""

    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = 0

    def __call__(self, req, timeout=None):
        self.calls += 1
        if self.calls > len(self.outcomes):
            raise AssertionError(
                f"urlopen called {self.calls} times but only {len(self.outcomes)} scripted")
        outcome = self.outcomes[self.calls - 1]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class FakeProgress:
    def __init__(self):
        self.warns = []

    def warn(self, msg):
        self.warns.append(msg)


@contextlib.contextmanager
def patched_urlopen(outcomes):
    orig = urllib.request.urlopen
    mock = FakeUrlopen(outcomes)
    urllib.request.urlopen = mock
    try:
        yield mock
    finally:
        urllib.request.urlopen = orig


@contextlib.contextmanager
def recorded_sleep():
    calls = []
    orig = time.sleep
    time.sleep = lambda s: calls.append(s)
    try:
        yield calls
    finally:
        time.sleep = orig


# ---------------------------------------------------------------------------
# Unit: _retry_after_seconds
# ---------------------------------------------------------------------------

def test_retry_after_seconds(ar):
    def hdr(value):
        m = Message()
        if value is not None:
            m["Retry-After"] = value
        return m

    check("retry-after: delta-seconds '5' -> 5.0", ar._retry_after_seconds(hdr("5")) == 5.0)
    check("retry-after: delta-seconds ' 120 ' -> 120.0", ar._retry_after_seconds(hdr(" 120 ")) == 120.0)
    check("retry-after: missing header -> None", ar._retry_after_seconds(hdr(None)) is None)
    check("retry-after: None headers -> None", ar._retry_after_seconds(None) is None)
    check("retry-after: zero -> None", ar._retry_after_seconds(hdr("0")) is None)
    check("retry-after: negative -> None", ar._retry_after_seconds(hdr("-5")) is None)
    check("retry-after: garbage -> None", ar._retry_after_seconds(hdr("soon")) is None)

    # HTTP-date form: a date ~100s in the future yields ~100s (tolerant).
    import datetime
    future = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=100)
    got = ar._retry_after_seconds(hdr(format_datetime(future, usegmt=True)))
    check("retry-after: future HTTP-date ~100s", got is not None and 95 <= got <= 105, f"got={got}")

    # A date in the past yields None (no negative waits).
    past = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=100)
    check("retry-after: past HTTP-date -> None", ar._retry_after_seconds(hdr(format_datetime(past, usegmt=True))) is None)


# ---------------------------------------------------------------------------
# Unit: _backoff_delay
# ---------------------------------------------------------------------------

def test_backoff_delay(ar):
    check("backoff: attempt 0 -> 2.0", ar._backoff_delay(0) == 2.0)
    check("backoff: attempt 1 -> 4.0", ar._backoff_delay(1) == 4.0)
    check("backoff: attempt 2 -> 8.0", ar._backoff_delay(2) == 8.0)
    check("backoff: attempt 3 -> 16.0", ar._backoff_delay(3) == 16.0)
    check("backoff: attempt 4 -> 30.0 (capped)", ar._backoff_delay(4) == ar.RETRY_BACKOFF_MAX)
    check("backoff: attempt 9 -> capped", ar._backoff_delay(9) == ar.RETRY_BACKOFF_MAX)
    check("backoff: retry_after honored verbatim", ar._backoff_delay(0, retry_after=5.0) == 5.0)
    check("backoff: retry_after larger than cap honored", ar._backoff_delay(0, retry_after=120.0) == 120.0)
    # Non-positive / None retry_after falls back to exponential.
    check("backoff: retry_after=0 -> exponential", ar._backoff_delay(0, retry_after=0) == 2.0)
    check("backoff: retry_after=None -> exponential", ar._backoff_delay(1, retry_after=None) == 4.0)


# ---------------------------------------------------------------------------
# llm_call: 429 handling
# ---------------------------------------------------------------------------

def test_llm_call_429_then_success(ar):
    cfg = make_cfg(retries=2)
    prog = FakeProgress()
    with patched_urlopen([http_error(429), FakeResp(SUCCESS_LLM)]) as mock, recorded_sleep() as sleeps:
        try:
            msg = ar.llm_call(cfg, [{"role": "user", "content": "hi"}], None, progress=prog)
            ok = msg.get("content") == "hello"
        except Exception as e:  # noqa: BLE001
            ok = False
            msg = f"{type(e).__name__}: {e}"
        check("llm_call: 429 then success returns message", ok, str(msg))
        check("llm_call: 429 then success makes 2 requests", mock.calls == 2, f"calls={mock.calls}")
        check("llm_call: 429 then success sleeps once (backoff 2s)", sleeps == [2.0], f"sleeps={sleeps}")
        check("llm_call: 429 retry warning logged",
              any("rate-limited" in w and "retry 1/2" in w for w in prog.warns), str(prog.warns))


def test_llm_call_persistent_429(ar):
    cfg = make_cfg(retries=2)
    with patched_urlopen([http_error(429)] * 3) as mock, recorded_sleep() as sleeps:
        raised = None
        try:
            ar.llm_call(cfg, [{"role": "user", "content": "hi"}], None)
        except ar.ReviewError as e:
            raised = str(e)
        check("llm_call: persistent 429 raises ReviewError", raised is not None, "no exception")
        check("llm_call: persistent 429 mentions rate-limited",
              raised is not None and "rate-limited" in raised, str(raised))
        check("llm_call: persistent 429 bounded to retries+1 requests", mock.calls == 3, f"calls={mock.calls}")
        check("llm_call: persistent 429 sleeps retries times", sleeps == [2.0, 4.0], f"sleeps={sleeps}")


def test_llm_call_retry_after_honored(ar):
    cfg = make_cfg(retries=2)
    with patched_urlopen([http_error(429, retry_after="5"), FakeResp(SUCCESS_LLM)]) as mock, recorded_sleep() as sleeps:
        try:
            msg = ar.llm_call(cfg, [{"role": "user", "content": "hi"}], None)
            ok = msg.get("content") == "hello"
        except Exception as e:  # noqa: BLE001
            ok = False
            msg = f"{type(e).__name__}: {e}"
        check("llm_call: Retry-After success returns message", ok, str(msg))
        check("llm_call: Retry-After delay used (5s not 2s)", sleeps == [5.0], f"sleeps={sleeps}")
        check("llm_call: Retry-After makes 2 requests", mock.calls == 2, f"calls={mock.calls}")


def test_llm_call_retries_zero_no_retry(ar):
    cfg = make_cfg(retries=0)
    with patched_urlopen([http_error(429)]) as mock, recorded_sleep() as sleeps:
        raised = None
        try:
            ar.llm_call(cfg, [{"role": "user", "content": "hi"}], None)
        except ar.ReviewError as e:
            raised = str(e)
        check("llm_call: retries=0 single 429 raises ReviewError", raised is not None, "no exception")
        check("llm_call: retries=0 makes exactly 1 request", mock.calls == 1, f"calls={mock.calls}")
        check("llm_call: retries=0 does not sleep", sleeps == [], f"sleeps={sleeps}")


def test_llm_call_500_still_retries(ar):
    # The 5xx path must keep retrying through the shared backoff helper.
    cfg = make_cfg(retries=1)
    with patched_urlopen([http_error(500, body=b'{"error": "boom"}'), FakeResp(SUCCESS_LLM)]) as mock, recorded_sleep() as sleeps:
        try:
            msg = ar.llm_call(cfg, [{"role": "user", "content": "hi"}], None)
            ok = msg.get("content") == "hello"
        except Exception as e:  # noqa: BLE001
            ok = False
            msg = f"{type(e).__name__}: {e}"
        check("llm_call: 500 then success returns message", ok, str(msg))
        check("llm_call: 500 backoff uses helper (2s)", sleeps == [2.0], f"sleeps={sleeps}")
        check("llm_call: 500 makes 2 requests", mock.calls == 2, f"calls={mock.calls}")


# ---------------------------------------------------------------------------
# probe_endpoint: 429 handling
# ---------------------------------------------------------------------------

def test_probe_429_then_success(ar):
    cfg = make_cfg(retries=2)
    with patched_urlopen([http_error(429), FakeResp(SUCCESS_PROBE)]) as mock, recorded_sleep() as sleeps:
        ok, detail, kind = ar.probe_endpoint(cfg, "test-key")
        check("probe: 429 then success ok=True", ok is True, f"ok={ok} detail={detail}")
        check("probe: 429 then success kind=None", kind is None, f"kind={kind}")
        check("probe: 429 then success makes 2 requests", mock.calls == 2, f"calls={mock.calls}")
        check("probe: 429 then success sleeps once (backoff 2s)", sleeps == [2.0], f"sleeps={sleeps}")


def test_probe_persistent_429(ar):
    cfg = make_cfg(retries=2)
    with patched_urlopen([http_error(429)] * 3) as mock, recorded_sleep() as sleeps:
        ok, detail, kind = ar.probe_endpoint(cfg, "test-key")
        check("probe: persistent 429 ok=False", ok is False, f"ok={ok}")
        check("probe: persistent 429 kind='server'", kind == "server", f"kind={kind}")
        check("probe: persistent 429 mentions rate limited", "rate limited" in detail, f"detail={detail}")
        check("probe: persistent 429 bounded to retries+1 requests", mock.calls == 3, f"calls={mock.calls}")
        check("probe: persistent 429 sleeps retries times", sleeps == [2.0, 4.0], f"sleeps={sleeps}")


def test_probe_retry_after_honored(ar):
    cfg = make_cfg(retries=2)
    with patched_urlopen([http_error(429, retry_after="5"), FakeResp(SUCCESS_PROBE)]) as mock, recorded_sleep() as sleeps:
        ok, detail, kind = ar.probe_endpoint(cfg, "test-key")
        check("probe: Retry-After success ok=True", ok is True, f"ok={ok} detail={detail}")
        check("probe: Retry-After delay used (5s not 2s)", sleeps == [5.0], f"sleeps={sleeps}")
        check("probe: Retry-After makes 2 requests", mock.calls == 2, f"calls={mock.calls}")


def test_probe_retries_zero_no_retry(ar):
    cfg = make_cfg(retries=0)
    with patched_urlopen([http_error(429)]) as mock, recorded_sleep() as sleeps:
        ok, detail, kind = ar.probe_endpoint(cfg, "test-key")
        check("probe: retries=0 single 429 ok=False", ok is False, f"ok={ok}")
        check("probe: retries=0 kind='server'", kind == "server", f"kind={kind}")
        check("probe: retries=0 makes exactly 1 request", mock.calls == 1, f"calls={mock.calls}")
        check("probe: retries=0 does not sleep", sleeps == [], f"sleeps={sleeps}")


def test_probe_401_not_retried(ar):
    # Auth failures must NOT be retried even though they are 4xx.
    cfg = make_cfg(retries=2)
    with patched_urlopen([http_error(401, body=b'{"error": "bad key"}')]) as mock, recorded_sleep() as sleeps:
        ok, detail, kind = ar.probe_endpoint(cfg, "test-key")
        check("probe: 401 ok=False", ok is False, f"ok={ok}")
        check("probe: 401 kind='auth'", kind == "auth", f"kind={kind}")
        check("probe: 401 makes exactly 1 request", mock.calls == 1, f"calls={mock.calls}")
        check("probe: 401 does not sleep", sleeps == [], f"sleeps={sleeps}")


def main():
    ar = load_tool()
    test_retry_after_seconds(ar)
    test_backoff_delay(ar)
    test_llm_call_429_then_success(ar)
    test_llm_call_persistent_429(ar)
    test_llm_call_retry_after_honored(ar)
    test_llm_call_retries_zero_no_retry(ar)
    test_llm_call_500_still_retries(ar)
    test_probe_429_then_success(ar)
    test_probe_persistent_429(ar)
    test_probe_retry_after_honored(ar)
    test_probe_retries_zero_no_retry(ar)
    test_probe_401_not_retried(ar)

    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    if failed:
        for name, _, detail in failed:
            print(f"FAILED: {name}\n  {detail}")
        sys.exit(1)


if __name__ == "__main__":
    main()