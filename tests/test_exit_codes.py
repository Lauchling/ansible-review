#!/usr/bin/env python3
"""Tests for the exit-code contract: expected failures must exit 2 cleanly.

The README reserves exit 1 for a completed failing review. Config errors,
malformed YAML, bad output paths and unexpected LLM payload shapes must all
exit 2 with a concise stderr message and no traceback.

Covers:
  - invalid numeric config (retries / max_turns / temperature / timeout)
  - malformed YAML (PyYAML branch via a fake module, plus the fallback parser)
  - unreadable config file, invalid --json / --markdown output paths
  - unexpected LLM payload shapes (top-level list, str choices/message, bad usage)
  - genuine completed review still exits 1 (fail) / 0 (pass) via a local fake endpoint

Run:  python3 tests/test_exit_codes.py
"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

TOOL = str(Path(__file__).resolve().parent.parent / "ansible_review.py")
RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, cond, detail))
    print(f"{'PASS' if cond else 'FAIL'}: {name}" + (f" — {detail}" if not cond and detail else ""))


def load_tool():
    spec = importlib.util.spec_from_file_location("ar_under_test", TOOL)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load tool module from {TOOL}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def run_tool(root, args_extra=None, env_extra=None, timeout=90):
    cmd = [sys.executable, TOOL] + (args_extra or [])
    e = dict(os.environ)
    e.pop("NO_COLOR", None)
    if env_extra:
        e.update(env_extra)
    return subprocess.run(cmd, cwd=str(root), capture_output=True,
                          text=True, timeout=timeout, env=e)


def no_traceback(text):
    return "Traceback (most recent call last)" not in text


def write_cfg(root, **overrides):
    """Write a minimal ansible-review.yaml in root; string values are quoted."""
    cfg = {"model": "fake-model", "endpoint": "http://127.0.0.1:9/v1", "api_key": "***", "max_turns": 1}
    cfg.update(overrides)
    lines = []
    for k, v in cfg.items():
        lines.append(f"{k}: {json.dumps(v) if isinstance(v, str) else v}")
    p = root / "ansible-review.yaml"
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return p


# ---------------------------------------------------------------------------
# Fake OpenAI-compatible endpoint (localhost only — never touches a cluster)
# ---------------------------------------------------------------------------

class FakeLLMHandler(BaseHTTPRequestHandler):
    verdict_response = None

    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        body = json.dumps(FakeLLMHandler.verdict_response).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def tool_call_response(verdict, score, summary="test verdict"):
    args = json.dumps({"verdict": verdict, "score": score, "summary": summary, "findings": []})
    return {"choices": [{"message": {"role": "assistant", "content": None,
                                     "tool_calls": [{"id": "call_1", "type": "function",
                                                     "function": {"name": "submit_report",
                                                                  "arguments": args}}]}}]}


def start_fake_llm():
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeLLMHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


# ---------------------------------------------------------------------------
# Unit: YAML parse errors translate to ReviewError
# ---------------------------------------------------------------------------

def test_yaml_error_translation(ar):
    fake = types.ModuleType("yaml")

    class YAMLError(Exception):
        pass

    class ScannerError(YAMLError):
        pass

    fake.YAMLError = YAMLError
    fake.ScannerError = ScannerError

    def boom(text):
        raise ScannerError("found character '\\t' that cannot start any token")

    fake.safe_load = boom
    sys.modules["yaml"] = fake
    try:
        with tempfile.TemporaryDirectory(prefix="ar-yc-") as tmp:
            bad = Path(tmp) / "bad.yaml"
            bad.write_text("a: b\n", encoding="utf-8")
            try:
                ar.load_config(bad)
                check("yaml: ScannerError -> ReviewError", False, "no exception raised")
            except ar.ReviewError as e:
                check("yaml: ScannerError -> ReviewError", "invalid YAML" in str(e) or "config" in str(e), str(e))
            except Exception as e:
                check("yaml: ScannerError -> ReviewError", False, f"{type(e).__name__}: {e}")
    finally:
        del sys.modules["yaml"]

    # unreadable config file -> ReviewError, not a raw OSError
    try:
        ar.load_config("/nonexistent/path/ansible-review.yaml")
        check("config: missing file -> ReviewError", False, "no exception raised")
    except ar.ReviewError:
        check("config: missing file -> ReviewError", True)
    except Exception as e:
        check("config: missing file -> ReviewError", False, f"{type(e).__name__}: {e}")


# ---------------------------------------------------------------------------
# Unit: output-path errors translate to ReviewError
# ---------------------------------------------------------------------------

def test_output_path_errors(ar):
    report = {"verdict": "fail", "score": 10, "summary": "s", "findings": [],
              "root": "/tmp", "model": "m", "endpoint": "e", "reviewed_at": "t"}
    with tempfile.TemporaryDirectory(prefix="ar-op-") as tmp:
        bad = str(Path(tmp) / "no-such-dir" / "out.json")
        try:
            ar.write_json(report, bad)
            check("json: bad path -> ReviewError", False, "no exception raised")
        except ar.ReviewError:
            check("json: bad path -> ReviewError", True)
        except Exception as e:
            check("json: bad path -> ReviewError", False, f"{type(e).__name__}: {e}")

        bad_md = str(Path(tmp) / "no-such-dir" / "out.md")
        try:
            ar.write_markdown(report, bad_md)
            check("markdown: bad path -> ReviewError", False, "no exception raised")
        except ar.ReviewError:
            check("markdown: bad path -> ReviewError", True)
        except Exception as e:
            check("markdown: bad path -> ReviewError", False, f"{type(e).__name__}: {e}")

        # valid path still works
        good = Path(tmp) / "ok.json"
        ar.write_json(report, str(good))
        check("json: valid path writes file", good.is_file())


# ---------------------------------------------------------------------------
# Unit: unexpected LLM payload shapes never escape as raw exceptions
# ---------------------------------------------------------------------------

class FakeResp:
    def __init__(self, data):
        self._data = data

    def read(self):
        return self._data

    def getcode(self):
        return 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_payload_shapes(ar):
    import urllib.request

    # (name, response bytes, expect_review_error)
    shapes = [
        ("top-level list", json.dumps([1, 2, 3]).encode(), True),
        ("choices[0] is str", json.dumps({"choices": ["oops"]}).encode(), True),
        ("choices is str", json.dumps({"choices": "oops"}).encode(), True),
        ("message is str", json.dumps({"choices": [{"message": "oops"}]}).encode(), True),
        ("message missing", json.dumps({"choices": [{}]}).encode(), True),
        ("usage tokens are str", json.dumps({"choices": [{"message": {"content": "hi"}}],
                                             "usage": {"completion_tokens": "abc"}}).encode(), False),
    ]
    cfg = {"endpoint": "http://127.0.0.1:9/v1", "model": "m", "api_key": "***", "retries": 0}
    orig = urllib.request.urlopen
    for name, data, expect_err in shapes:
        urllib.request.urlopen = lambda req, timeout=None, _d=data: FakeResp(_d)
        stats = {"completion_tokens": 0, "prompt_tokens": 0, "llm_time": 0.0, "calls": 0}
        try:
            msg = ar.llm_call(cfg, [{"role": "user", "content": "hi"}], None, stats=stats)
            if expect_err:
                check(f"shape[{name}]: ReviewError raised", False, "no exception raised")
            else:
                check(f"shape[{name}]: tolerated, tokens counted as 0",
                      msg.get("content") == "hi" and stats["completion_tokens"] == 0,
                      f"msg={msg!r} stats={stats}")
        except ar.ReviewError:
            check(f"shape[{name}]: ReviewError raised", expect_err)
        except Exception as e:
            check(f"shape[{name}]: ReviewError raised", False, f"{type(e).__name__}: {e}")
        finally:
            urllib.request.urlopen = orig


# ---------------------------------------------------------------------------
# Unit: invalid numeric config rejected before any network activity
# ---------------------------------------------------------------------------

def test_numeric_config_validation(ar):
    cases = [
        ("retries='abc'", {"retries": "abc"}),
        ("retries=2.5", {"retries": 2.5}),
        ("retries=-1", {"retries": -1}),
        ("temperature='warm'", {"temperature": "warm"}),
        ("temperature=-0.5", {"temperature": -0.5}),
        ("timeout='soon'", {"timeout": "soon"}),
        ("timeout=0", {"timeout": 0}),
    ]
    for name, overrides in cases:
        cfg = {"endpoint": "http://127.0.0.1:9/v1", "model": "m", "api_key": "***", "max_turns": 1}
        cfg.update(overrides)
        try:
            ar.llm_call(cfg, [{"role": "user", "content": "hi"}], None)
            check(f"config[{name}]: ReviewError", False, "no exception raised")
        except ar.ReviewError:
            check(f"config[{name}]: ReviewError", True)
        except Exception as e:
            check(f"config[{name}]: ReviewError", False, f"{type(e).__name__}: {e}")

    # max_turns is validated at the start of run_agent, before any LLM call
    with tempfile.TemporaryDirectory(prefix="ar-mt-") as tmp:
        progress = ar.Progress(verbose=False, color=False)
        for name, val in [("max_turns='many'", "many"), ("max_turns=-3", -3)]:
            cfg = {"endpoint": "http://127.0.0.1:9/v1", "model": "m", "api_key": "***", "max_turns": val}
            try:
                ar.run_agent(cfg, Path(tmp), "rules", ar.make_excluder({}), "(tree)", progress)
                check(f"config[{name}]: ReviewError", False, "no exception raised")
            except ar.ReviewError:
                check(f"config[{name}]: ReviewError", True)
            except Exception as e:
                check(f"config[{name}]: ReviewError", False, f"{type(e).__name__}: {e}")


# ---------------------------------------------------------------------------
# Integration: subprocess exit codes
# ---------------------------------------------------------------------------

def test_subprocess_numeric_triggers():
    triggers = [
        ("retries string", {"retries": "abc"}),
        ("retries float", {"retries": 2.5}),
        ("max_turns string", {"max_turns": "many"}),
        ("temperature string", {"temperature": "warm"}),
        ("timeout string", {"timeout": "soon"}),
    ]
    for name, overrides in triggers:
        with tempfile.TemporaryDirectory(prefix="ar-sc-") as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            fake_home.mkdir()
            write_cfg(root, **overrides)
            p = run_tool(root, env_extra={"HOME": str(fake_home), "USERPROFILE": str(fake_home)})
            ok = p.returncode == 2 and no_traceback(p.stderr) and "review failed" in p.stderr
            check(f"exit2[{name}]", ok, f"rc={p.returncode} stderr_tail={p.stderr.strip()[-200:]!r}")


def test_subprocess_bad_yaml():
    # A tab-indented line is rejected by both the PyYAML branch (ScannerError)
    # and the fallback parser — whichever is active must exit 2 cleanly.
    with tempfile.TemporaryDirectory(prefix="ar-yaml-") as tmp:
        root = Path(tmp)
        fake_home = root / "home"
        fake_home.mkdir()
        (root / "ansible-review.yaml").write_text(
            "model: m\nendpoint: http://127.0.0.1:9/v1\napi_key: ***\n\tbroken: true\n",
            encoding="utf-8")
        p = run_tool(root, env_extra={"HOME": str(fake_home), "USERPROFILE": str(fake_home)})
        ok = p.returncode == 2 and no_traceback(p.stderr) and "review failed" in p.stderr
        check("exit2[malformed YAML]", ok, f"rc={p.returncode} stderr_tail={p.stderr.strip()[-200:]!r}")


def test_subprocess_review_verdicts():
    server = start_fake_llm()
    port = server.server_address[1]
    base = f"http://127.0.0.1:{port}/v1"
    try:
        # completed FAIL review -> exit 1, JSON report written
        FakeLLMHandler.verdict_response = tool_call_response("fail", 10)
        with tempfile.TemporaryDirectory(prefix="ar-rv-") as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            fake_home.mkdir()
            env = {"HOME": str(fake_home), "USERPROFILE": str(fake_home)}
            write_cfg(root, endpoint=base, max_turns=3)
            out = root / "report.json"
            p = run_tool(root, ["--json", str(out)], env_extra=env)
            check("fail review exits 1", p.returncode == 1,
                  f"rc={p.returncode} stderr_tail={p.stderr.strip()[-300:]!r}")
            check("fail review: no traceback", no_traceback(p.stderr), p.stderr.strip()[-300:])
            check("fail review: json report written", out.is_file())

            # invalid --json path on an otherwise valid review -> exit 2, no traceback
            p2 = run_tool(root, ["--json", str(root / "no-such-dir" / "out.json")], env_extra=env)
            check("bad --json path exits 2", p2.returncode == 2 and no_traceback(p2.stderr),
                  f"rc={p2.returncode} stderr_tail={p2.stderr.strip()[-300:]!r}")

            # invalid --markdown path -> exit 2, no traceback
            p3 = run_tool(root, ["--markdown", str(root / "no-such-dir" / "out.md")], env_extra=env)
            check("bad --markdown path exits 2", p3.returncode == 2 and no_traceback(p3.stderr),
                  f"rc={p3.returncode} stderr_tail={p3.stderr.strip()[-300:]!r}")

        # completed PASS review -> exit 0
        FakeLLMHandler.verdict_response = tool_call_response("pass", 95)
        with tempfile.TemporaryDirectory(prefix="ar-rv-") as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            fake_home.mkdir()
            write_cfg(root, endpoint=base, max_turns=3)
            p = run_tool(root, env_extra={"HOME": str(fake_home), "USERPROFILE": str(fake_home)})
            check("pass review exits 0", p.returncode == 0,
                  f"rc={p.returncode} stderr_tail={p.stderr.strip()[-300:]!r}")
    finally:
        server.shutdown()


# ---------------------------------------------------------------------------
# Unit: non-latin-1 API keys fail fast with a clear ReviewError (the HTTP
# header encoder is latin-1; a stray non-ASCII char would otherwise crash the
# request deep inside http.client with an opaque UnicodeEncodeError).
# ---------------------------------------------------------------------------

def test_api_key_validation(ar):
    bad = "sk-\u2026bad"  # contains U+2026 HORIZONTAL ELLIPSIS

    # non-ASCII api_key straight from config
    try:
        ar.resolve_api_key({"api_key": bad})
        check("api_key: non-latin-1 config key -> ReviewError", False, "no exception raised")
    except ar.ReviewError as e:
        check("api_key: non-latin-1 config key -> ReviewError",
              "header" in str(e) or "HTTP" in str(e), str(e))
    except Exception as e:
        check("api_key: non-latin-1 config key -> ReviewError", False,
              f"{type(e).__name__}: {e}")

    # non-ASCII api_key pulled from the environment
    os.environ["AR_TEST_BAD_KEY"] = bad
    try:
        ar.resolve_api_key({"api_key_env": "AR_TEST_BAD_KEY"})
        check("api_key: non-latin-1 env key -> ReviewError", False, "no exception raised")
    except ar.ReviewError as e:
        check("api_key: non-latin-1 env key -> ReviewError",
              "header" in str(e) or "HTTP" in str(e), str(e))
    except Exception as e:
        check("api_key: non-latin-1 env key -> ReviewError", False,
              f"{type(e).__name__}: {e}")
    finally:
        del os.environ["AR_TEST_BAD_KEY"]

    # ASCII keys are accepted unchanged
    ascii_key = "sk-" + "123"
    try:
        val = ar.resolve_api_key({"api_key": ascii_key})
        check("api_key: ASCII key accepted", val == ascii_key, repr(val))
    except Exception as e:
        check("api_key: ASCII key accepted", False, f"{type(e).__name__}: {e}")


def main():
    ar = load_tool()
    test_yaml_error_translation(ar)
    test_output_path_errors(ar)
    test_payload_shapes(ar)
    test_numeric_config_validation(ar)
    test_api_key_validation(ar)
    test_subprocess_numeric_triggers()
    test_subprocess_bad_yaml()
    test_subprocess_review_verdicts()

    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    if failed:
        for name, _, detail in failed:
            print(f"FAILED: {name}\n  {detail}")
        sys.exit(1)


if __name__ == "__main__":
    main()