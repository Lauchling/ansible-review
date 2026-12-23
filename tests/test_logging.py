#!/usr/bin/env python3
"""Test harness for ansible-review terminal logging.

Drives the real tool against a scripted mock of the OpenAI-compatible
chat/completions endpoint (stdlib only). Asserts exit codes, stdout purity,
and the stderr progress log for each scenario.

Run:  python3 tests/test_logging.py
"""
import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

# Repo-relative so the suite runs from a checkout or anywhere else.
TOOL = str(Path(__file__).resolve().parent.parent / "ansible_review.py")

# The rules.md the fixture writes (kept in sync with make_fixture).
FIXTURE_RULES = "# Rules\n\n- I1: No state: latest without a pin.\n- N1: Every task has a name.\n"

RESULTS = []


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class MockLLM:
    """Scripted chat/completions endpoint. Replays SCRIPT; repeats last msg."""

    def __init__(self, script, fail_first=0):
        self.script = script
        self.fail_first = fail_first  # return HTTP 500 for the first N requests
        self.i = 0
        outer = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                if outer.i < outer.fail_first:
                    outer.i += 1
                    body = b'{"error": "mock server error"}'
                    self.send_response(500)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                msg = outer.script[min(outer.i, len(outer.script) - 1)]
                outer.i += 1
                body = json.dumps({
                    "id": "chatcmpl-mock", "object": "chat.completion",
                    "choices": [{"index": 0, "message": msg,
                                 "finish_reason": "tool_calls" if msg.get("tool_calls") else "stop"}],
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        self.server = HTTPServer(("127.0.0.1", free_port()), H)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


def tc(call_id, name, args_obj, raw_args=None):
    """Build a scripted assistant message with one tool call."""
    return {"role": "assistant", "content": None, "tool_calls": [
        {"id": call_id, "type": "function",
         "function": {"name": name,
                      "arguments": raw_args if raw_args is not None else json.dumps(args_obj)}}]}


def text_msg(text):
    return {"role": "assistant", "content": text}


def make_fixture(root):
    """Tiny ansible tree with deliberate issues."""
    (root / "roles" / "web" / "tasks").mkdir(parents=True)
    (root / "inventory").mkdir(parents=True)
    (root / "site.yml").write_text(
        "---\n- hosts: all\n  tasks:\n"
        "    - name: install thing\n      apt: name=thing state=latest\n"
        "    - name: run stuff\n      shell: echo hi\n", encoding="utf-8")
    (root / "roles" / "web" / "tasks" / "main.yml").write_text(
        "---\n- name: web tasks\n  debug:\n    msg: hello\n", encoding="utf-8")
    (root / "inventory" / "hosts").write_text("web1\nweb2\n", encoding="utf-8")
    (root / "rules.md").write_text(FIXTURE_RULES, encoding="utf-8")


def expected_rules_loaded():
    """The 'rules loaded: N rules' line the tool should print.

    Computed from the tool's own merge logic (imported, not duplicated) so the
    expectation stays correct even as the repo's rules.md grows or shrinks.
    """
    spec = importlib.util.spec_from_file_location("ar_under_test", TOOL)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load tool module from {TOOL}")
    ar = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ar)
    repo_rules = Path(TOOL).parent / "rules.md"
    if repo_rules.is_file():
        merged = ar.combine_rules(FIXTURE_RULES, repo_rules.read_text(encoding="utf-8"))
    else:
        merged = FIXTURE_RULES
    count = sum(1 for ln in merged.splitlines() if ar._RULE_LINE_RE.match(ln))
    return f"rules loaded: {count} rules"


def write_config(root, port, extra=""):
    # The dummy key is quoted on purpose: a plain YAML scalar cannot start
    # with '*' (alias indicator), so 'api_key: ***' is a ScannerError under
    # PyYAML. Quoting keeps the fixture valid for both parser paths.
    (root / "test.yaml").write_text(
        f"model: test-model\nendpoint: http://127.0.0.1:{port}/v1\n"
        f"api_key: \"***\"\nrules: rules.md\nmax_turns: 30\n{extra}",
        encoding="utf-8")


def run_tool(root, args_extra=None, env=None):
    cmd = [sys.executable, TOOL, "--config", "test.yaml"] + (args_extra or [])
    e = dict(os.environ)
    e.pop("NO_COLOR", None)
    if env:
        e.update(env)
    p = subprocess.run(cmd, cwd=str(root), capture_output=True, text=True, timeout=60, env=e)
    return p


def check(name, cond, detail=""):
    RESULTS.append((name, cond, detail))
    print(f"{'PASS' if cond else 'FAIL'}: {name}" + (f" — {detail}" if not cond and detail else ""))


def scenario(name, script, extra_args=None, fail_first=0, cfg_extra="", env=None,
             expect_code=None, expect_in=None, expect_not_in=None, stderr_has=None):
    mock = MockLLM(script, fail_first=fail_first)
    try:
        with tempfile.TemporaryDirectory(prefix="ar-test-") as tmp:
            root = Path(tmp)
            make_fixture(root)
            write_config(root, mock.port, extra=cfg_extra)
            p = run_tool(root, args_extra=extra_args, env=env)
            out, err = p.stdout, p.stderr

            if expect_code is not None:
                check(f"{name}: exit code {expect_code}", p.returncode == expect_code,
                      f"got {p.returncode}\nstderr:\n{err}")
            if expect_in:
                for needle in expect_in:
                    check(f"{name}: stderr contains {needle!r}", needle in err,
                          f"missing from stderr:\n{err}")
            if expect_not_in:
                for needle in expect_not_in:
                    check(f"{name}: stdout free of {needle!r}", needle not in out,
                          f"unexpected in stdout:\n{out}")
            if stderr_has:
                for needle in stderr_has:
                    check(f"{name}: stderr contains {needle!r}", needle in err,
                          f"missing from stderr:\n{err}")
            return p
    finally:
        mock.stop()


def main():
    submit_fail = tc("c9", "submit_report", {
        "verdict": "fail", "score": 55,
        "summary": "Playbook has idempotency issues.",
        "findings": [
            {"severity": "critical", "rule": "I1", "file": "site.yml", "line": 4,
             "message": "state=latest without pin"},
            {"severity": "warning", "rule": "N1", "file": "site.yml", "line": 5,
             "message": "task name ok but shell used"},
        ],
    })
    submit_pass = tc("c9", "submit_report", {
        "verdict": "pass", "score": 95, "summary": "Clean playbook.", "findings": [],
    })

    # T1: happy path, fail verdict — full progress log, stdout purity, json+md out
    p = scenario(
        "T1 happy/fail",
        [tc("c1", "list_dir", {"path": "."}),
         tc("c2", "read_file", {"path": "site.yml"}),
         tc("c3", "search_files", {"pattern": "state: latest"}),
         submit_fail],
        extra_args=["--json", "report.json", "--markdown", "report.md"],
        expect_code=1,
        stderr_has=[
            "ansible-review 0.1.0",
            "Phase 1/3 · Prepare",
            expected_rules_loaded(),
            "directory tree:",
            "Phase 2/3 · Review playbook",
            "Turn 1/30 — waiting for model…",
            "→ list_dir path=.",
            "✓ list_dir → 5 entries",
            "Turn 2/30 — waiting for model…",
            "→ read_file path=site.yml",
            "✓ read_file →",
            "Turn 3/30 — waiting for model…",
            "→ search_files pattern='state: latest'",
            "✓ search_files → 1 matches",
            "Turn 4/30 — waiting for model…",
            "→ submit_report",
            "✓ submit_report received (2 findings)",
            "Phase 3/3 · Finalize report",
            "✓ done — verdict FAIL score 55/100 · 2 findings (1 critical, 1 warnings, 0 info)",
        ],
        expect_not_in=["Phase", "Turn ", "→ ", "✓ "],  # stdout must stay report-only
    )
    # stdout has the rendered report
    check("T1: stdout has VERDICT", "VERDICT: FAIL" in p.stdout, p.stdout[:200])

    # re-run to check json/md files (scenario tmpdir is gone; redo quickly)
    mock = MockLLM([tc("c1", "list_dir", {"path": "."}), submit_fail])
    try:
        with tempfile.TemporaryDirectory(prefix="ar-test-") as tmp:
            root = Path(tmp)
            make_fixture(root)
            write_config(root, mock.port)
            p = run_tool(root, ["--json", "report.json", "--markdown", "report.md"])
            check("T1b: json report written", (root / "report.json").is_file())
            check("T1b: markdown report written", (root / "report.md").is_file())
            check("T1b: json verdict correct",
                  json.loads((root / "report.json").read_text())["verdict"] == "fail")
    finally:
        mock.stop()

    # T2: pass verdict → exit 0
    scenario("T2 pass", [tc("c1", "list_dir", {"path": "."}), submit_pass],
             expect_code=0,
             stderr_has=["✓ done — verdict PASS", "0 findings (0 critical, 0 warnings, 0 info)"])

    # T3: verbose adds raw args + result preview
    scenario("T3 verbose", [tc("c1", "read_file", {"path": "site.yml"}), submit_fail],
             extra_args=["--verbose"],
             expect_code=1,
             stderr_has=["raw args:", "result:"])

    # T4: budget exhaustion → exit 2, warn logged
    scenario("T4 budget exhausted",
             [text_msg("I am still exploring, please wait.")] * 3,
             cfg_extra="max_turns: 1\n",
             expect_code=2,
             stderr_has=[
                 "Turn 1/1 — waiting for model…",
                 "! turn budget exhausted (1 turns)",
                 "✗ review failed: agent did not submit a report within max_turns",
             ])

    # T5: malformed tool args → logged, loop continues, then submits
    scenario("T5 malformed args", [
        tc("c1", "read_file", None, raw_args="{not valid json,,,"),
        submit_fail,
    ],
        expect_code=1,
        stderr_has=[
            "✗ read_file — tool arguments were not valid JSON",
            "✓ submit_report received (2 findings)",
        ])

    # T6: connection refused → exit 2 (retries=0 so it fails fast)
    mock = MockLLM([submit_fail])
    port_dead = mock.server.server_address[1]
    mock.stop()
    with tempfile.TemporaryDirectory(prefix="ar-test-") as tmp:
        root = Path(tmp)
        make_fixture(root)
        write_config(root, port_dead, extra="retries: 0\n")
        p = run_tool(root)
        check("T6 connection refused: exit 2", p.returncode == 2, f"got {p.returncode}")
        check("T6 connection refused: error logged",
              "✗ review failed: LLM request failed" in p.stderr, p.stderr[-300:])

    # T7: sandbox escape rejected + logged, then submits
    scenario("T7 sandbox escape", [
        tc("c1", "read_file", {"path": "../../etc/passwd"}),
        submit_fail,
    ],
        expect_code=1,
        stderr_has=[
            "✗ read_file → path escapes review root",
            "✓ submit_report received",
        ])

    # T8: HTTP 500 → retry warning logged, then success
    scenario("T8 retry on 500", [submit_fail], fail_first=1,
             cfg_extra="retries: 1\n",
             expect_code=1,
             stderr_has=[
                 "! LLM request failed (HTTP 500",
                 "retry 1/1 in 2s",
                 "✓ submit_report received",
             ])

    # T9: model replies without tool call → nudge logged
    scenario("T9 no-tool-call nudge", [
        text_msg("Let me think about this playbook..."),
        submit_fail,
    ],
        expect_code=1,
        stderr_has=[
            "! model replied without a tool call",
            "✓ submit_report received",
        ])

    # Summary
    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    if failed:
        for name, _, detail in failed:
            print(f"FAILED: {name}\n  {detail}")
        sys.exit(1)


if __name__ == "__main__":
    main()