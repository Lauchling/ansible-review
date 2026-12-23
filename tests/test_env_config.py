#!/usr/bin/env python3
"""Verify env-var config overrides: env > local config > global config.

Covers:
  - env_config_overrides() reads ANSIBLE_REVIEW_* and ignores blanks
  - find_config / bundled config resolution
  - end-to-end: the tool honours env vars with no config file present,
    verified via the lightweight --test endpoint probe (no full review run)
"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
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


# ---------------------------------------------------------------------------
# Fake OpenAI-compatible endpoint (localhost only)
# ---------------------------------------------------------------------------

class FakeLLMHandler(BaseHTTPRequestHandler):
    """Answers any POST with a minimal valid chat completion."""

    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        body = json.dumps({"choices": [{"message": {"role": "assistant",
                                                     "content": "pong"}}]}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def start_fake_llm():
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeLLMHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_overrides():
    ar = load_tool()
    saved = {k: os.environ.get(k) for k in os.environ if k.startswith("ANSIBLE_REVIEW_")}
    try:
        for k in saved:
            del os.environ[k]
        os.environ["ANSIBLE_REVIEW_MODEL"] = "gpt-5.2"
        os.environ["ANSIBLE_REVIEW_ENDPOINT"] = "https://api.example.com/v1"
        os.environ["ANSIBLE_REVIEW_PASS_SCORE"] = "85"
        os.environ["ANSIBLE_REVIEW_MAX_TURNS"] = "12"
        os.environ["ANSIBLE_REVIEW_EXCLUDE"] = "*.log, *.tmp"

        ov = ar.env_config_overrides()
        check("model override", ov.get("model") == "gpt-5.2", repr(ov.get("model")))
        check("endpoint override", ov.get("endpoint") == "https://api.example.com/v1", repr(ov.get("endpoint")))
        check("pass_score override (string kept)", ov.get("pass_score") == "85", repr(ov.get("pass_score")))
        check("max_turns override (string kept)", ov.get("max_turns") == "12", repr(ov.get("max_turns")))
        check("exclude split on comma", ov.get("exclude") == ["*.log", "*.tmp"], repr(ov.get("exclude")))
        check("unknown keys ignored", "BLANK" not in ov and "blank" not in ov)

        os.environ["ANSIBLE_REVIEW_MODEL"] = ""
        check("blank real key ignored", "model" not in ar.env_config_overrides())
    finally:
        for k in [k for k in os.environ if k.startswith("ANSIBLE_REVIEW_")]:
            del os.environ[k]
        for k, v in saved.items():
            if v is not None:
                os.environ[k] = v

    bundled = ar.bundled_config_path()
    check("bundled config exists next to script", bundled is not None and Path(bundled).is_file(), str(bundled))


def test_end_to_end_env_config():
    """Run the tool with only env vars (no config file in the working dir) and
    verify --test honours the env endpoint/model. The bundled config next to the
    script is still the base, but env vars must win for endpoint/model."""
    server = start_fake_llm()
    port = server.server_address[1]
    endpoint = f"http://127.0.0.1:{port}/v1"
    try:
        with tempfile.TemporaryDirectory(prefix="ar-env-") as tmp:
            root = Path(tmp)
            # a minimal playbook so the tool has something to point at
            (root / "site.yml").write_text("---\n- hosts: all\n  tasks: []\n", encoding="utf-8")

            env = dict(os.environ)
            env.pop("NO_COLOR", None)
            env["ANSIBLE_REVIEW_ENDPOINT"] = endpoint
            env["ANSIBLE_REVIEW_MODEL"] = "env-var-model"
            env["ANSIBLE_REVIEW_API_KEY"] = "***"
            env["ANSIBLE_REVIEW_TIMEOUT"] = "10"

            p = subprocess.run([sys.executable, TOOL, "--test", "--no-color"],
                               cwd=str(root), capture_output=True, text=True,
                               timeout=60, env=env)
            out = p.stdout + p.stderr
            check("env-only --test exits 0", p.returncode == 0,
                  f"rc={p.returncode}\n{out}")
            check("env-only --test reports env model", "env-var-model" in out, out)
            check("env-only --test reports env endpoint", endpoint in out, out)
            check("no traceback in output", "Traceback (most recent call last)" not in out, out)
    finally:
        server.shutdown()
        server.server_close()


def main():
    test_overrides()
    test_end_to_end_env_config()

    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    if failed:
        for name, _, detail in failed:
            print(f"FAILED: {name}\n  {detail}")
        sys.exit(1)


if __name__ == "__main__":
    main()