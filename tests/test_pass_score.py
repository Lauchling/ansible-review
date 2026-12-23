#!/usr/bin/env python3
"""Tests for the configurable passing-score verdict gate.

Covers:
  - resolve_pass_score: default, configured, invalid values
  - apply_pass_score: verdict recomputation against the threshold
  - end-to-end: exit code reflects the gated verdict (config + --pass-score)

Run:  python3 tests/test_pass_score.py
"""
import importlib.util
import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_logging import (  # noqa: E402
    TOOL, MockLLM, make_fixture, write_config, tc,
)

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


def run(root, args_extra=None):
    cmd = [sys.executable, TOOL, "--config", "test.yaml"] + (args_extra or [])
    e = dict(os.environ)
    e.pop("NO_COLOR", None)
    return subprocess.run(cmd, cwd=str(root), capture_output=True, text=True, timeout=60, env=e)


def main():
    ar = load_tool()

    # ---- unit: resolve_pass_score -----------------------------------------
    check("default pass_score is 70", ar.resolve_pass_score({}) == 70)
    check("configured pass_score is used", ar.resolve_pass_score({"pass_score": 85}) == 85)
    check("pass_score 0 is valid", ar.resolve_pass_score({"pass_score": 0}) == 0)
    check("pass_score 100 is valid", ar.resolve_pass_score({"pass_score": 100}) == 100)
    try:
        ar.resolve_pass_score({"pass_score": 150})
        check("out-of-range pass_score rejected", False, "no error raised")
    except ar.ReviewError:
        check("out-of-range pass_score rejected", True)
    try:
        ar.resolve_pass_score({"pass_score": "abc"})
        check("non-integer pass_score rejected", False, "no error raised")
    except ar.ReviewError:
        check("non-integer pass_score rejected", True)

    # ---- unit: apply_pass_score -------------------------------------------
    rep = {"verdict": "pass", "score": 55}
    out, note = ar.apply_pass_score(rep, 70)
    check("score below threshold flips pass->fail", out["verdict"] == "fail" and note is not None)
    rep = {"verdict": "fail", "score": 85}
    out, note = ar.apply_pass_score(rep, 70)
    check("score above threshold flips fail->pass", out["verdict"] == "pass" and note is not None)
    rep = {"verdict": "pass", "score": 70}
    out, note = ar.apply_pass_score(rep, 70)
    check("score equal to threshold stays pass", out["verdict"] == "pass" and note is None)
    rep = {"verdict": "pass", "score": None}
    out, note = ar.apply_pass_score(rep, 70)
    check("missing score leaves verdict untouched", out["verdict"] == "pass" and note is None)

    # ---- end-to-end: config threshold gates the verdict --------------------
    def e2e(script_msg, extra_args=None, cfg_extra="pass_score: 70\n"):
        with tempfile.TemporaryDirectory(prefix="ar-ps-") as tmp:
            root = Path(tmp)
            make_fixture(root)
            mock = MockLLM([script_msg])
            try:
                write_config(root, mock.port, extra=cfg_extra)
                return run(root, args_extra=extra_args)
            finally:
                mock.stop()

    # (a) model says pass, score 55, pass_score 70 -> exit 1
    p = e2e(tc("c1", "submit_report", {"verdict": "pass", "score": 55, "summary": "m", "findings": []}))
    check("e2e: score< threshold forces exit 1", p.returncode == 1, f"got {p.returncode}\n{p.stderr}")
    check("e2e: verdict downgraded to FAIL", "VERDICT: FAIL" in p.stdout, p.stdout[:200])
    check("e2e: gate note logged", "verdict 'pass' -> 'fail'" in p.stderr, p.stderr[-300:])

    # (b) model says fail, score 85, pass_score 70 -> exit 0
    p = e2e(tc("c1", "submit_report", {"verdict": "fail", "score": 85, "summary": "m", "findings": []}))
    check("e2e: score>= threshold forces exit 0", p.returncode == 0, f"got {p.returncode}\n{p.stderr}")
    check("e2e: verdict upgraded to PASS", "VERDICT: PASS" in p.stdout, p.stdout[:200])

    # (c) --pass-score overrides the config
    p = e2e(tc("c1", "submit_report", {"verdict": "pass", "score": 85, "summary": "m", "findings": []}),
            extra_args=["--pass-score", "90"])
    check("e2e: --pass-score overrides config (exit 1)", p.returncode == 1, f"got {p.returncode}\n{p.stderr}")

    # (d) invalid --pass-score is rejected
    p = e2e(tc("c1", "submit_report", {"verdict": "pass", "score": 85, "summary": "m", "findings": []}),
            extra_args=["--pass-score", "150"])
    check("e2e: out-of-range --pass-score rejected", p.returncode == 2, f"got {p.returncode}\n{p.stderr}")
    check("e2e: rejection message logged", "--pass-score must be between 0 and 100" in p.stderr,
          p.stderr[-300:])

    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    if failed:
        for name, _, detail in failed:
            print(f"FAILED: {name}\n  {detail}")
        sys.exit(1)


if __name__ == "__main__":
    main()