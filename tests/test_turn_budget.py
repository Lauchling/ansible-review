#!/usr/bin/env python3
"""Turn-budget accounting: exact LLM call counts + matching prompt/README wording.

Contract under test: the harness makes at most `max_turns` exploration turns
plus ONE final forced submission attempt when the budget is exhausted — so at
most `max_turns + 1` LLM calls in total, deterministically. The system prompt
and the README must describe the same contract with the same wording, and the
progress log must name the extra attempt.

Run:  python3 tests/test_turn_budget.py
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

# Repo-relative so the suite runs from a checkout or anywhere else.
TOOL = str(Path(__file__).resolve().parent.parent / "ansible_review.py")
README = Path(TOOL).parent / "README.md"

# The shared contract phrase: must appear in the system prompt, the progress
# log, and the README, word for word.
FINAL_PHRASE = "one final forced submission attempt"

FIXTURE_RULES = "# Rules\n\n- I1: No state: latest without a pin.\n- N1: Every task has a name.\n"

RESULTS = []


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class MockLLM:
    """Scripted chat/completions endpoint that records every request body."""

    def __init__(self, script):
        self.script = script
        self.requests = []  # one entry per HTTP POST (== one LLM call)
        outer = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                try:
                    outer.requests.append(json.loads(raw))
                except (json.JSONDecodeError, UnicodeDecodeError):
                    outer.requests.append(None)
                i = len(outer.requests) - 1
                msg = outer.script[min(i, len(outer.script) - 1)]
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

            def log_message(self, format, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", free_port()), H)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


def tc(call_id, name, args_obj):
    return {"role": "assistant", "content": None, "tool_calls": [
        {"id": call_id, "type": "function",
         "function": {"name": name, "arguments": json.dumps(args_obj)}}]}


def text_msg(text):
    return {"role": "assistant", "content": text}


def make_fixture(root):
    (root / "roles" / "web" / "tasks").mkdir(parents=True)
    (root / "site.yml").write_text(
        "---\n- hosts: all\n  tasks:\n"
        "    - name: install thing\n      apt: name=thing state=latest\n", encoding="utf-8")
    (root / "roles" / "web" / "tasks" / "main.yml").write_text(
        "---\n- name: web tasks\n  debug:\n    msg: hello\n", encoding="utf-8")
    (root / "rules.md").write_text(FIXTURE_RULES, encoding="utf-8")


def write_config(root, port, max_turns):
    (root / "test.yaml").write_text(
        f"model: test-model\nendpoint: http://127.0.0.1:{port}/v1\n"
        f"api_key: \"***\"\nrules: rules.md\nmax_turns: {max_turns}\n",
        encoding="utf-8")


def run_tool(root):
    cmd = [sys.executable, TOOL, "--config", "test.yaml"]
    e = dict(os.environ)
    e.pop("NO_COLOR", None)
    return subprocess.run(cmd, cwd=str(root), capture_output=True, text=True, timeout=60, env=e)


def check(name, cond, detail=""):
    RESULTS.append((name, cond, detail))
    print(f"{'PASS' if cond else 'FAIL'}: {name}" + (f" — {detail}" if not cond and detail else ""))


def run_scenario(name, script, max_turns):
    """Run the tool against the mock; return (proc, mock)."""
    mock = MockLLM(script)
    try:
        with tempfile.TemporaryDirectory(prefix="ar-turns-") as tmp:
            root = Path(tmp)
            make_fixture(root)
            write_config(root, mock.port, max_turns)
            return run_tool(root), mock
    finally:
        mock.stop()


def submit_tc(call_id, verdict="fail", score=40):
    return tc(call_id, "submit_report", {
        "verdict": verdict, "score": score,
        "summary": "Playbook has idempotency issues.",
        "findings": [],
    })


REPORT_JSON = json.dumps({
    "verdict": "fail", "score": 40,
    "summary": "Submitted as plain text from the forced final attempt.",
    "findings": [],
})


def main():
    # --- max_turns = 0: no exploration turn; exactly one forced attempt ------
    p, mock = run_scenario("B0 exhausted", [text_msg("I am still exploring, please wait.")], 0)
    check("B0: exactly 1 LLM call (forced attempt only)", len(mock.requests) == 1,
          f"got {len(mock.requests)}")
    check("B0: exit 2 when the forced attempt does not submit", p.returncode == 2,
          f"rc={p.returncode}\nstderr:\n{p.stderr}")
    check("B0: exhaustion named in the log",
          "turn budget exhausted (0 turns)" in p.stderr and FINAL_PHRASE in p.stderr,
          p.stderr[-400:])
    check("B0: no report on stdout", "VERDICT" not in p.stdout, p.stdout[:200])

    p, mock = run_scenario("B0 submit", [submit_tc("c9")], 0)
    check("B0b: exactly 1 LLM call", len(mock.requests) == 1, f"got {len(mock.requests)}")
    check("B0b: exit 1 on the forced submission", p.returncode == 1,
          f"rc={p.returncode}\nstderr:\n{p.stderr}")
    check("B0b: forced attempt announced", "submit_report (final, forced)" in p.stderr,
          p.stderr[-400:])
    check("B0b: report rendered", "VERDICT: FAIL" in p.stdout, p.stdout[:200])

    # --- max_turns = 1: one exploration turn + one forced attempt ------------
    p, mock = run_scenario("B1 exhausted", [text_msg("Still exploring."), text_msg("Still exploring.")], 1)
    check("B1: exactly 2 LLM calls (turn + forced)", len(mock.requests) == 2,
          f"got {len(mock.requests)}")
    check("B1: exit 2 when neither submits", p.returncode == 2, f"rc={p.returncode}")
    check("B1: turn counter shows the budget", "Turn 1/1" in p.stderr, p.stderr[-400:])
    check("B1: exhaustion named in the log",
          "turn budget exhausted (1 turns)" in p.stderr and FINAL_PHRASE in p.stderr,
          p.stderr[-400:])

    p, mock = run_scenario("B1 forced text submit",
                           [text_msg("I am still exploring."), text_msg(REPORT_JSON)], 1)
    check("B1b: exactly 2 LLM calls", len(mock.requests) == 2, f"got {len(mock.requests)}")
    check("B1b: exit 1 — the forced attempt submitted as text", p.returncode == 1,
          f"rc={p.returncode}\nstderr:\n{p.stderr}")
    check("B1b: report rendered", "VERDICT: FAIL" in p.stdout, p.stdout[:200])

    # --- max_turns = N (3): N exploration turns + one forced attempt ---------
    p, mock = run_scenario("BN exhausted", [text_msg("Exploring.")] * 4, 3)
    check("BN: exactly 4 LLM calls (3 turns + forced)", len(mock.requests) == 4,
          f"got {len(mock.requests)}")
    check("BN: exit 2 when nothing submits", p.returncode == 2, f"rc={p.returncode}")
    check("BN: turn counter shows the budget", "Turn 3/3" in p.stderr, p.stderr[-400:])
    check("BN: exhaustion named in the log",
          "turn budget exhausted (3 turns)" in p.stderr and FINAL_PHRASE in p.stderr,
          p.stderr[-400:])

    p, mock = run_scenario("BN early submit",
                           [tc("c1", "list_dir", {"path": "."}), submit_tc("c9", verdict="pass", score=95)], 3)
    check("BNb: budget is a ceiling, not a requirement (2 calls)", len(mock.requests) == 2,
          f"got {len(mock.requests)}")
    check("BNb: exit 0 on early pass submission", p.returncode == 0,
          f"rc={p.returncode}\nstderr:\n{p.stderr}")

    # --- the prompt states the same contract it enforces --------------------
    p, mock = run_scenario("B prompt", [submit_tc("c9", verdict="pass", score=95)], 3)
    system = mock.requests[0]["messages"][0]
    check("B prompt: system role", system.get("role") == "system")
    check("B prompt: budget stated with the configured number",
          "3 assistant turns" in system.get("content", ""), system.get("content", "")[:400])
    check("B prompt: final forced attempt documented to the model",
          FINAL_PHRASE in system.get("content", ""), system.get("content", "")[:400])

    # --- README documents the same contract, word for word -------------------
    readme = README.read_text(encoding="utf-8")
    check("README: same phrase as the prompt", FINAL_PHRASE in readme,
          f"missing {FINAL_PHRASE!r} in README.md")
    check("README: explicit call accounting", "max_turns + 1" in readme,
          "missing 'max_turns + 1' in README.md")
    check("README: budget phrased as assistant turns",
          "max_turns` assistant" in readme or "max_turns` assistant" in readme.replace("**", ""),
          "README does not describe the budget in assistant turns")

    # --- determinism: same script, same call count, same exit code -----------
    first, _ = run_scenario("B det run1", [text_msg("Exploring."), text_msg("Exploring.")], 1)
    second, mock2 = run_scenario("B det run2", [text_msg("Exploring."), text_msg("Exploring.")], 1)
    check("determinism: identical exit codes", first.returncode == second.returncode == 2,
          f"rc={first.returncode}/{second.returncode}")
    check("determinism: identical call counts", len(mock2.requests) == 2,
          f"got {len(mock2.requests)}")

    # Summary
    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    if failed:
        for name, _, detail in failed:
            print(f"FAILED: {name}\n  {detail}")
        sys.exit(1)


if __name__ == "__main__":
    main()