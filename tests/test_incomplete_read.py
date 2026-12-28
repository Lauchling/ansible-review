#!/usr/bin/env python3
"""Regression coverage for truncated-response handling (http.client.IncompleteRead).

A server (or an intermediary proxy) that closes the connection before the
declared Content-Length has been sent raises http.client.IncompleteRead
inside urllib's resp.read(). IncompleteRead is a subclass of
http.client.HTTPException — NOT of URLError, HTTPError, OSError or
TimeoutError — so none of llm_call / probe_endpoint's pre-existing retry
handlers caught it: the raw exception escaped to the CLI's generic
'unexpected error' catch-all (exit 2) and the review died on a transient
network blip instead of being retried.

Reproduced with a local server that sends valid headers whose Content-Length
exceeds the body it actually sends, then hangs up — the exact symptom seen
in the wild:  IncompleteRead(12582 bytes read, 9853 more expected)

Checks (all must pass on any runtime >= 3.9):
  - exception-hierarchy facts that motivate the new catch
  - llm_call: first connection truncated, second valid -> returns the message,
    exactly one retry warning, two connections made
  - llm_call retries=0: truncated response -> ReviewError mentioning
    'IncompleteRead', no bare escape
  - llm_call retries=1: all connections truncated -> one retry warning, then
    ReviewError mentioning 'connection lost'
  - probe_endpoint: truncated response -> (False, '...connection lost...',
    'connectivity')
  - CLI end-to-end -> exit 2, clean 'review failed' message mentioning
    IncompleteRead, no traceback, not the generic catch-all path

Run:  python3 tests/test_incomplete_read.py
"""
import http.client
import importlib.util
import json
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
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


class TruncatingServer:
    """Serves minimal OpenAI-compatible responses.

    The first ``truncate`` connections get valid headers whose Content-Length
    exceeds the body actually sent, then the connection is closed — raising
    http.client.IncompleteRead in the client. Later connections get a full,
    valid response.
    """

    def __init__(self, truncate=1):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.connections = []
        self.truncate = truncate
        self.served = 0
        self.body = json.dumps(
            {"choices": [{"message": {"role": "assistant", "content": "ok"}}]}
        ).encode("utf-8")
        self._stop = False
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    @property
    def endpoint(self):
        host, port = self.sock.getsockname()
        return f"http://{host}:{port}/v1"

    def _loop(self):
        self.sock.settimeout(0.5)
        while not self._stop:
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            self.connections.append(conn)
            try:
                self._handle(conn)
            except OSError:
                pass
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

    def _handle(self, conn):
        conn.settimeout(10)
        # Drain the request (headers + declared body) before answering.
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = conn.recv(65536)
            if not chunk:
                return
            buf += chunk
        head, _, rest = buf.partition(b"\r\n\r\n")
        declared = 0
        for line in head.split(b"\r\n"):
            key, _, val = line.partition(b":")
            if key.strip().lower() == b"content-length":
                declared = int(val.strip())
        need = declared - len(rest)
        while need > 0:
            chunk = conn.recv(min(need, 65536))
            if not chunk:
                return
            need -= len(chunk)
        self.served += 1
        if self.served <= self.truncate:
            # Valid headers claiming more body than we send, then hang up.
            conn.sendall(
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: application/json\r\n"
                b"Connection: close\r\n"
                b"Content-Length: " + str(len(self.body) + 4096).encode()
                + b"\r\n\r\n"
            )
            conn.sendall(self.body[: len(self.body) // 2])
        else:
            conn.sendall(
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: application/json\r\n"
                b"Connection: close\r\n"
                b"Content-Length: " + str(len(self.body)).encode()
                + b"\r\n\r\n"
            )
            conn.sendall(self.body)

    def wait_for_connections(self, n, timeout=10.0):
        deadline = time.monotonic() + timeout
        while len(self.connections) < n and time.monotonic() < deadline:
            time.sleep(0.05)

    def stop(self):
        self._stop = True
        try:
            self.sock.close()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Exception-hierarchy facts that motivate the new catch
# ---------------------------------------------------------------------------

def test_exception_hierarchy_facts():
    check("IncompleteRead is not a URLError subclass (old code missed it)",
          not issubclass(http.client.IncompleteRead, urllib.error.URLError))
    check("IncompleteRead is not an OSError subclass",
          not issubclass(http.client.IncompleteRead, OSError))
    check("IncompleteRead is not a TimeoutError subclass",
          not issubclass(http.client.IncompleteRead, TimeoutError))
    check("RemoteDisconnected is an HTTPException subclass (covered too)",
          issubclass(http.client.RemoteDisconnected, http.client.HTTPException))


# ---------------------------------------------------------------------------
# llm_call: truncated response is retried, then succeeds
# ---------------------------------------------------------------------------

def test_llm_call_truncated_then_success(ar):
    srv = TruncatingServer(truncate=1)
    try:
        cfg = {"endpoint": srv.endpoint, "model": "m", "api_key": "***",
               "timeout": 10, "retries": 2}
        prog = RecordingProgress()
        stats = new_stats()
        msg = ar.llm_call(cfg, [{"role": "user", "content": "hi"}], None,
                          progress=prog, stats=stats)
        check("llm_call: truncated first response retried, second succeeds",
              isinstance(msg, dict) and msg.get("content") == "ok",
              f"msg={msg!r}")
        warns = [w for w in prog.warned
                 if "IncompleteRead" in w and "retry 1/2" in w]
        check("retry warning recorded exactly once", len(warns) == 1,
              f"warnings={prog.warned!r}")
        srv.wait_for_connections(2)
        check("two connections made", len(srv.connections) == 2,
              f"connections={len(srv.connections)}")
    finally:
        srv.stop()


def test_llm_call_truncated_no_retry(ar):
    srv = TruncatingServer(truncate=99)
    try:
        cfg = {"endpoint": srv.endpoint, "model": "m", "api_key": "***",
               "timeout": 10, "retries": 0}
        try:
            ar.llm_call(cfg, [{"role": "user", "content": "hi"}], None)
            check("llm_call retries=0 -> ReviewError", False, "unexpected success")
        except ar.ReviewError as e:
            check("llm_call retries=0 -> ReviewError mentioning IncompleteRead",
                  "IncompleteRead" in str(e), f"message={e!r}")
        except Exception as e:
            check("llm_call retries=0 -> ReviewError", False,
                  f"raw {type(e).__name__} escaped: {e}")
    finally:
        srv.stop()


def test_llm_call_truncated_retries_then_fails(ar):
    srv = TruncatingServer(truncate=99)
    try:
        cfg = {"endpoint": srv.endpoint, "model": "m", "api_key": "***",
               "timeout": 10, "retries": 1}
        prog = RecordingProgress()
        try:
            ar.llm_call(cfg, [{"role": "user", "content": "hi"}], None,
                        progress=prog)
            check("llm_call retries=1 -> ReviewError", False, "unexpected success")
        except ar.ReviewError as e:
            check("llm_call retries=1 -> ReviewError mentioning 'connection lost'",
                  "connection lost" in str(e) and "IncompleteRead" in str(e),
                  f"message={e!r}")
        except Exception as e:
            check("llm_call retries=1 -> ReviewError", False,
                  f"raw {type(e).__name__} escaped: {e}")
        warns = [w for w in prog.warned
                 if "retry 1/1" in w and "IncompleteRead" in w]
        check("retry warning recorded exactly once", len(warns) == 1,
              f"warnings={prog.warned!r}")
        srv.wait_for_connections(2)
        check("two connections made", len(srv.connections) >= 2,
              f"connections={len(srv.connections)}")
    finally:
        srv.stop()


# ---------------------------------------------------------------------------
# probe_endpoint: truncated response is a clean connectivity failure
# ---------------------------------------------------------------------------

def test_probe_endpoint_truncated(ar):
    srv = TruncatingServer(truncate=99)
    try:
        cfg = {"endpoint": srv.endpoint, "model": "m", "timeout": 10, "retries": 1}
        try:
            ok, detail, kind = ar.probe_endpoint(cfg, "sk-test")
            check("probe_endpoint -> (False, '...connection lost...', 'connectivity')",
                  ok is False and kind == "connectivity"
                  and "connection lost" in detail and "IncompleteRead" in detail,
                  f"got ({ok!r}, {detail!r}, {kind!r})")
        except Exception as e:
            check("probe_endpoint truncated handled", False,
                  f"raw {type(e).__name__} escaped: {e}")
    finally:
        srv.stop()


# ---------------------------------------------------------------------------
# CLI end-to-end: the exit-2 contract must use the clean review-failed path
# ---------------------------------------------------------------------------

def test_cli_truncated_exit2():
    srv = TruncatingServer(truncate=99)
    try:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "ansible-review.yaml").write_text(
                f"model: \"m\"\nendpoint: \"{srv.endpoint}\"\napi_key: \"***\"\n"
                f"timeout: 10\nretries: 1\nmax_turns: 1\n",
                encoding="utf-8",
            )
            (root / "rules.md").write_text(
                "# Test rules\n\n## Cleanliness\n\n- N1: Every task has a name\n",
                encoding="utf-8",
            )
            p = subprocess.run([sys.executable, TOOL, "--no-color"],
                               cwd=str(root), capture_output=True, text=True,
                               timeout=120)
        check("cli truncated exits 2", p.returncode == 2, f"rc={p.returncode}")
        check("cli: no traceback",
              "Traceback (most recent call last)" not in p.stderr,
              p.stderr.strip()[-300:])
        check("cli: clean 'review failed' message mentioning IncompleteRead",
              "review failed" in p.stderr and "IncompleteRead" in p.stderr,
              p.stderr.strip()[-300:])
        check("cli: not the generic catch-all path",
              "unexpected error" not in p.stderr, p.stderr.strip()[-300:])
    finally:
        srv.stop()


def main():
    ar = load_tool()
    test_exception_hierarchy_facts()
    test_llm_call_truncated_then_success(ar)
    test_llm_call_truncated_no_retry(ar)
    test_llm_call_truncated_retries_then_fails(ar)
    test_probe_endpoint_truncated(ar)
    test_cli_truncated_exit2()

    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    if failed:
        for name, _, detail in failed:
            print(f"FAILED: {name}\n  {detail}")
        sys.exit(1)


if __name__ == "__main__":
    main()