#!/usr/bin/env python3
"""Tests for reasoning-field preservation in ansible-review.

The tool must keep the provider's reasoning fields (reasoning_content,
reasoning) on assistant messages so that:
  - providers that require them echoed back on later turns keep working
  - --verbose renders them on stderr (never on stdout)
  - --dump-messages contains them

Drives the real tool against a scripted mock of the OpenAI-compatible
chat/completions endpoint (stdlib only) and asserts echo-back round-trips,
dump contents, verbose rendering, and behavior when no reasoning is returned.

Run:  python3 tests/test_reasoning.py
"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

TOOL = str(Path(__file__).resolve().parent.parent / "ansible_review.py")
FIXTURE_RULES = "# Rules\n\n- I1: No state: latest without a pin.\n- N1: Every task has a name.\n"

RESULTS = []


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class MockLLM:
    """Scripted endpoint that also records every request body it receives."""

    def __init__(self, script):
        self.script = script
        self.requests = []  # parsed request bodies, in arrival order
        self.i = 0
        outer = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                try:
                    outer.requests.append(json.loads(raw))
                except json.JSONDecodeError:
                    outer.requests.append(None)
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


def tc(call_id, name, args_obj, reasoning=None, field="reasoning_content"):
    """Scripted assistant message with one tool call and optional reasoning."""
    msg = {"role": "assistant", "content": None,
           "tool_calls": [{"id": call_id, "type": "function",
                           "function": {"name": name,
                                        "arguments": json.dumps(args_obj)}}]}
    if reasoning is not None:
        msg[field] = reasoning
    return msg


def text_msg(text, reasoning=None, field="reasoning_content"):
    """Scripted assistant message with plain-text content."""
    msg = {"role": "assistant", "content": text}
    if reasoning is not None:
        msg[field] = reasoning
    return msg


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


def write_config(root, port, extra=""):
    # Dummy key quoted: plain scalars cannot start with '*' (YAML alias).
    text = (f"model: test-model\nendpoint: http://127.0.0.1:{port}/v1\n"
            f"api_key: \"***\"\nrules: rules.md\nmax_turns: 30\n")
    if extra:
        text += extra
    (root / "test.yaml").write_text(text, encoding="utf-8")


def run_tool(root, args_extra=None):
    cmd = [sys.executable, TOOL, "--config", "test.yaml"] + (args_extra or [])
    e = dict(os.environ)
    e.pop("NO_COLOR", None)
    p = subprocess.run(cmd, cwd=str(root), capture_output=True, text=True, timeout=60, env=e)
    return p


def check(name, cond, detail=""):
    RESULTS.append((name, cond, detail))
    print(f"{'PASS' if cond else 'FAIL'}: {name}" + (f" — {detail}" if not cond and detail else ""))


def run_scenario(script, args_extra=None, cfg_extra=""):
    """Run the tool once against a fresh mock.

    Returns (proc, dump, requests): the completed process, the parsed
    --dump-messages file (or None), and the mock's recorded request bodies.
    """
    mock = MockLLM(script)
    try:
        with tempfile.TemporaryDirectory(prefix="ar-reasoning-") as tmp:
            root = Path(tmp)
            make_fixture(root)
            write_config(root, mock.port, extra=cfg_extra)
            p = run_tool(root, args_extra)
            dump_path = root / "dump.json"
            dump = json.loads(dump_path.read_text()) if dump_path.is_file() else None
            return p, dump, list(mock.requests)
    finally:
        mock.stop()


REPORT_JSON = json.dumps({
    "verdict": "fail", "score": 55, "summary": "Idempotency issues.",
    "findings": [{"severity": "critical", "rule": "I1", "file": "site.yml", "line": 4,
                  "message": "state=latest without pin"}],
})


def submit_msg():
    return tc("c9", "submit_report", {
        "verdict": "fail", "score": 55,
        "summary": "Playbook has idempotency issues.",
        "findings": [
            {"severity": "critical", "rule": "I1", "file": "site.yml", "line": 4,
             "message": "state=latest without pin"},
        ],
    })


def main():
    REASON = "First I need to see the tree, then read the playbook files."

    # R1: reasoning_content on a tool-call message — preserved, echoed back on
    # the next request, dumped, shown in --verbose, and kept out of stdout.
    script = [tc("c1", "list_dir", {"path": "."}, reasoning=REASON), submit_msg()]
    p, dump, reqs = run_scenario(script, ["--verbose", "--dump-messages", "dump.json"])
    check("R1: exit code 1 (fail verdict)", p.returncode == 1,
          f"got {p.returncode}\nstderr tail:\n{p.stderr[-400:]}")
    check("R1: verbose stderr renders reasoning", f"model reasoning: {REASON}" in p.stderr,
          f"missing from stderr:\n{p.stderr[-600:]}")
    check("R1: stdout free of reasoning", REASON not in p.stdout, p.stdout[:300])
    check("R1: dump has reasoning_content on assistant message",
          dump is not None and len(dump) > 2 and dump[2].get("reasoning_content") == REASON,
          f"dump={json.dumps(dump)[:300] if dump else 'missing'}")
    check("R1: tool result in dump",
          dump is not None and len(dump) > 3 and dump[3].get("role") == "tool")
    check("R1: next request echoes reasoning back",
          len(reqs) >= 2 and reqs[1]["messages"][2].get("reasoning_content") == REASON,
          f"reqs={len(reqs)}")
    check("R1: dump matches second request prefix (round-trip)",
          dump is not None and len(reqs) >= 2 and dump[:4] == reqs[1]["messages"],
          "dump prefix != messages sent with request 2")

    # R1b: same run without --verbose — reasoning stays out of stderr/stdout but
    # is still dumped and echoed.
    p, dump, reqs = run_scenario(script, ["--dump-messages", "dump.json"])
    check("R1b: exit code 1", p.returncode == 1, f"got {p.returncode}")
    check("R1b: stderr free of reasoning",
          "model reasoning" not in p.stderr and REASON not in p.stderr, p.stderr[-400:])
    check("R1b: stdout free of reasoning", REASON not in p.stdout)
    check("R1b: dump still has reasoning",
          dump is not None and len(dump) > 2 and dump[2].get("reasoning_content") == REASON)
    check("R1b: next request still echoes reasoning back",
          len(reqs) >= 2 and reqs[1]["messages"][2].get("reasoning_content") == REASON)

    # R2: reasoning on the final message (plain-text submit, no tool call).
    FINAL_REASON = "I have enough evidence to finalize the report."
    script = [text_msg(REPORT_JSON, reasoning=FINAL_REASON)]
    p, dump, reqs = run_scenario(script, ["--verbose", "--dump-messages", "dump.json"])
    check("R2: exit code 1", p.returncode == 1,
          f"got {p.returncode}\nstderr tail:\n{p.stderr[-400:]}")
    check("R2: verbose renders reasoning of final message",
          f"model reasoning: {FINAL_REASON}" in p.stderr, p.stderr[-500:])
    check("R2: dump has reasoning on final assistant message",
          dump is not None and len(dump) > 2 and dump[-1].get("reasoning_content") == FINAL_REASON)
    check("R2: single request", len(reqs) == 1, f"reqs={len(reqs)}")
    check("R2: stdout free of reasoning", FINAL_REASON not in p.stdout)

    # R3: provider returns no reasoning fields — nothing changes, nothing leaks.
    script = [tc("c1", "list_dir", {"path": "."}), submit_msg()]
    p, dump, reqs = run_scenario(script, ["--verbose", "--dump-messages", "dump.json"])
    check("R3: exit code 1", p.returncode == 1, f"got {p.returncode}")
    check("R3: no 'model reasoning' line in verbose", "model reasoning" not in p.stderr,
          p.stderr[-400:])
    check("R3: dump assistant messages carry no reasoning keys",
          dump is not None and all(
              "reasoning_content" not in m and "reasoning" not in m
              for m in dump if m.get("role") == "assistant"))
    check("R3: no reasoning injected into requests",
          all("reasoning_content" not in m and "reasoning" not in m
              for req in reqs for m in req["messages"]))

    # R4: the `reasoning` field (OpenRouter-style) is preserved and echoed.
    R4 = "Thinking with the reasoning field."
    script = [tc("c1", "list_dir", {"path": "."}, reasoning=R4, field="reasoning"), submit_msg()]
    p, dump, reqs = run_scenario(script, ["--verbose", "--dump-messages", "dump.json"])
    check("R4: exit code 1", p.returncode == 1, f"got {p.returncode}")
    check("R4: verbose renders reasoning field", f"model reasoning: {R4}" in p.stderr,
          p.stderr[-400:])
    check("R4: dump has reasoning field",
          dump is not None and len(dump) > 2 and dump[2].get("reasoning") == R4)
    check("R4: next request echoes reasoning field back",
          len(reqs) >= 2 and reqs[1]["messages"][2].get("reasoning") == R4)

    # R5: non-string reasoning value (dict) — preserved as-is, JSON-rendered in verbose.
    R5 = {"type": "summary", "summary": "Summarized reasoning."}
    script = [tc("c1", "list_dir", {"path": "."}, reasoning=R5, field="reasoning"), submit_msg()]
    p, dump, reqs = run_scenario(script, ["--verbose", "--dump-messages", "dump.json"])
    check("R5: exit code 1", p.returncode == 1, f"got {p.returncode}")
    check("R5: dump preserves dict reasoning",
          dump is not None and len(dump) > 2 and dump[2].get("reasoning") == R5)
    check("R5: next request echoes dict reasoning back",
          len(reqs) >= 2 and reqs[1]["messages"][2].get("reasoning") == R5)
    check("R5: verbose renders JSON-encoded reasoning",
          'model reasoning: {"type": "summary", "summary": "Summarized reasoning."}' in p.stderr,
          p.stderr[-400:])

    # R6: empty reasoning value is skipped (not echoed, not logged, not dumped).
    script = [tc("c1", "list_dir", {"path": "."}, reasoning=""), submit_msg()]
    p, dump, reqs = run_scenario(script, ["--verbose", "--dump-messages", "dump.json"])
    check("R6: exit code 1", p.returncode == 1, f"got {p.returncode}")
    check("R6: no reasoning line in verbose", "model reasoning" not in p.stderr, p.stderr[-400:])
    check("R6: dump has no reasoning key",
          dump is not None and all(
              "reasoning_content" not in m and "reasoning" not in m
              for m in dump if m.get("role") == "assistant"))

    # R7: forced final submission after the turn budget — reasoning rendered and
    # the final assistant message present in the dump.
    FINAL_REASON = "Forced final submission with reasoning."
    script = [text_msg("I am still exploring, please wait."),
              text_msg(REPORT_JSON, reasoning=FINAL_REASON)]
    p, dump, reqs = run_scenario(script, ["--verbose", "--dump-messages", "dump.json"],
                                 cfg_extra="max_turns: 1\n")
    check("R7: exit code 1", p.returncode == 1,
          f"got {p.returncode}\nstderr tail:\n{p.stderr[-400:]}")
    check("R7: verbose renders reasoning of forced final message",
          f"model reasoning: {FINAL_REASON}" in p.stderr, p.stderr[-500:])
    check("R7: dump includes final assistant message with reasoning",
          dump is not None and len(dump) > 2 and dump[-1].get("reasoning_content") == FINAL_REASON)
    check("R7: two requests (turn + forced final)", len(reqs) == 2, f"reqs={len(reqs)}")
    check("R7: stdout free of reasoning", FINAL_REASON not in p.stdout)

    # Summary
    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    if failed:
        for name, _, detail in failed:
            print(f"FAILED: {name}\n  {detail}")
        sys.exit(1)


if __name__ == "__main__":
    main()