#!/usr/bin/env python3
"""Regression coverage for socket-timeout handling across Python versions.

On Python <= 3.9, socket.timeout is a subclass of OSError but NOT of
TimeoutError (it only became an alias of TimeoutError in 3.10). urllib's
AbstractHTTPHandler re-raises read timeouts from getresponse() bare, so
`except TimeoutError` alone misses them there: the timeout escapes llm_call /
probe_endpoint without retry and without the clean ReviewError path (the CLI
degrades to the generic 'unexpected error' catch-all). The fix catches
(TimeoutError, socket.timeout) in both handlers — harmless duplication on
3.10+, essential on 3.9.

Python 3.9.25 result (reproduced with a black-hole endpoint that accepts TCP
connections but never responds):
  - llm_call(retries=0): bare socket.timeout escaped, no ReviewError
  - llm_call(retries=1): bare socket.timeout escaped, NO retry performed
  - probe_endpoint:     bare socket.timeout escaped, NO retry performed
  - CLI:                exit 2 via the catch-all, message 'unexpected error:
                        timeout: timed out' instead of the clean
                        'review failed: LLM request failed — timeout'
Python 3.13.5: all of the above handled correctly (retry + clean errors).

Every check below runs on any runtime >= 3.9 and must pass there:
  - timeout with retries=0  -> ReviewError mentioning 'timeout', no bare escape
  - timeout with retries=1  -> exactly one retry warning, then ReviewError
  - probe_endpoint timeout  -> (False, '...timed out...', 'connectivity')
  - CLI end-to-end          -> exit 2, clean 'review failed' message, no traceback

Run:  python3 tests/test_timeout_handling.py
"""
import importlib.util
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

TOOL = str(Path(__file__).resolve().parent.parent / "ansible_review.py")
RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, cond, detail))
    print(f"{'PASS' if cond else 'FAIL'}: {name}"
          + (f" — {detail}" if not cond and detail else ""))


def load_tool():
    spec = importlib.util.spec_from_file_location("ar_under_test", TOOL)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load tool module from {TOOL}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def new_stats():
    return {"completion_tokens": 0, "prompt_tokens": 0, "llm_time": 0.0, "calls": 0}


class RecordingProgress:
    """Captures warn() calls so retry behaviour can be asserted deterministically."""

    def __init__(self):
        self.warned = []

    def warn(self, msg):
        self.warned.append(msg)


class Blackhole:
    """Accepts TCP connections, holds them open, never sends a response.

    urllib blocks until its socket timeout fires — the exact symptom under test.
    """

    def __init__(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.accepted = []
        self._stop = False
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def _loop(self):
        self.sock.settimeout(0.5)
        while not self._stop:
            try:
                conn, _ = self.sock.accept()
                self.accepted.append(conn)  # held forever, never answered
            except socket.timeout:
                continue
            except OSError:
                return

    @property
    def endpoint(self):
        host, port = self.sock.getsockname()
        return f"http://{host}:{port}/v1"

    def wait_for_connections(self, n, timeout=5.0):
        deadline = time.monotonic() + timeout
        while len(self.accepted) < n and time.monotonic() < deadline:
            time.sleep(0.05)

    def stop(self):
        self._stop = True
        try:
            self.sock.close()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Exception-hierarchy facts that motivate the tuple catch (version-specific)
# ---------------------------------------------------------------------------

def test_exception_hierarchy_facts():
    if sys.version_info >= (3, 10):
        check(f"py{sys.version_info.major}.{sys.version_info.minor}: "
              "socket.timeout is TimeoutError",
              socket.timeout is TimeoutError)
    else:
        check(f"py{sys.version_info.major}.{sys.version_info.minor}: "
              "socket.timeout is NOT a TimeoutError subclass",
              not issubclass(socket.timeout, TimeoutError),
              f"issubclass={issubclass(socket.timeout, TimeoutError)}")


# ---------------------------------------------------------------------------
# llm_call: timeout becomes a clean ReviewError (exit-2 path), never a bare leak
# ---------------------------------------------------------------------------

def test_llm_call_timeout_no_retry(ar):
    bh = Blackhole()
    try:
        cfg = {"endpoint": bh.endpoint, "model": "m", "api_key": "***",
               "timeout": 1, "retries": 0}
        stats = new_stats()
        t0 = time.monotonic()
        try:
            ar.llm_call(cfg, [{"role": "user", "content": "hi"}], None, stats=stats)
            check("llm_call timeout -> ReviewError", False, "unexpected success")
        except ar.ReviewError as e:
            check("llm_call timeout -> ReviewError mentioning 'timeout'",
                  "timeout" in str(e), f"message={e!r}")
        except Exception as e:
            check("llm_call timeout -> ReviewError", False,
                  f"raw {type(e).__name__} escaped: {e}")
        elapsed = time.monotonic() - t0
        check("llm_call timeout respects the configured timeout",
              0.8 <= elapsed < 6.0, f"elapsed={elapsed:.2f}s")
        check("llm_call timeout: no retry with retries=0", len(bh.accepted) == 1,
              f"connections={len(bh.accepted)}")
    finally:
        bh.stop()


def test_llm_call_timeout_retries_then_fails(ar):
    bh = Blackhole()
    try:
        cfg = {"endpoint": bh.endpoint, "model": "m", "api_key": "***",
               "timeout": 1, "retries": 1}
        prog = RecordingProgress()
        stats = new_stats()
        try:
            ar.llm_call(cfg, [{"role": "user", "content": "hi"}], None,
                        progress=prog, stats=stats)
            check("llm_call timeout retries then ReviewError", False,
                  "unexpected success")
        except ar.ReviewError as e:
            check("llm_call timeout retries then ReviewError",
                  "timeout" in str(e), f"message={e!r}")
        except Exception as e:
            check("llm_call timeout retries then ReviewError", False,
                  f"raw {type(e).__name__} escaped: {e}")
        retry_warns = [w for w in prog.warned if "retry 1/1" in w and "timeout" in w]
        check("timeout retry warning recorded exactly once",
              len(retry_warns) == 1, f"warnings={prog.warned!r}")
        bh.wait_for_connections(2)
        check("timeout retried: two connections made", len(bh.accepted) >= 2,
              f"connections={len(bh.accepted)}")
    finally:
        bh.stop()


# ---------------------------------------------------------------------------
# probe_endpoint: timeout is a clean (False, detail, 'connectivity') result
# ---------------------------------------------------------------------------

def test_probe_endpoint_timeout(ar):
    bh = Blackhole()
    try:
        cfg = {"endpoint": bh.endpoint, "model": "m", "timeout": 1, "retries": 1}
        t0 = time.monotonic()
        try:
            ok, detail, kind = ar.probe_endpoint(cfg, "sk-test")
            check("probe_endpoint timeout -> (False, '...timed out...', 'connectivity')",
                  ok is False and kind == "connectivity" and "timed out" in detail,
                  f"got ({ok!r}, {detail!r}, {kind!r})")
        except Exception as e:
            check("probe_endpoint timeout handled", False,
                  f"raw {type(e).__name__} escaped: {e}")
        elapsed = time.monotonic() - t0
        check("probe_endpoint timeout retried (two attempts + backoff)",
              2.5 <= elapsed < 10.0, f"elapsed={elapsed:.2f}s")
        bh.wait_for_connections(2)
        check("probe_endpoint timeout: two connections made",
              len(bh.accepted) >= 2, f"connections={len(bh.accepted)}")
    finally:
        bh.stop()


# ---------------------------------------------------------------------------
# CLI end-to-end: the exit-2 contract must use the clean review-failed path
# ---------------------------------------------------------------------------

def test_cli_timeout_exit2():
    bh = Blackhole()
    try:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "ansible-review.yaml").write_text(
                f"model: \"m\"\nendpoint: \"{bh.endpoint}\"\napi_key: \"***\"\n"
                f"timeout: 1\nretries: 0\nmax_turns: 1\n",
                encoding="utf-8",
            )
            p = subprocess.run([sys.executable, TOOL, "--no-color"],
                               cwd=str(root), capture_output=True, text=True,
                               timeout=120)
        check("cli timeout exits 2", p.returncode == 2, f"rc={p.returncode}")
        check("cli timeout: no traceback",
              "Traceback (most recent call last)" not in p.stderr,
              p.stderr.strip()[-300:])
        check("cli timeout: clean 'review failed' message mentioning timeout",
              "review failed" in p.stderr and "timeout" in p.stderr,
              p.stderr.strip()[-300:])
        check("cli timeout: not the generic catch-all path",
              "unexpected error" not in p.stderr, p.stderr.strip()[-300:])
    finally:
        bh.stop()


def main():
    ar = load_tool()
    test_exception_hierarchy_facts()
    test_llm_call_timeout_no_retry(ar)
    test_llm_call_timeout_retries_then_fails(ar)
    test_probe_endpoint_timeout(ar)
    test_cli_timeout_exit2()

    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    if failed:
        for name, _, detail in failed:
            print(f"FAILED: {name}\n  {detail}")
        sys.exit(1)


if __name__ == "__main__":
    main()