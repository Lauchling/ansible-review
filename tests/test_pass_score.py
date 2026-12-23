#!/usr/bin/env python3
"""Tests for the fail-closed verdict gate (score validation + critical veto).

Policy under test:
  - the submitted score is required and must be an integer in [0, 100];
    missing, non-integer, or out-of-range scores fail the run with exit 2
    (never clamped, never silently ignored);
  - the harness gates the verdict on the score: pass only if score >=
    pass_score (default 70), regardless of the model's own verdict;
  - a report containing any critical finding can never pass, no matter how
    high the score.

Covers:
  - resolve_pass_score: default, configured, invalid values
  - finalize: score validation (missing / non-integer / out-of-range)
  - apply_pass_score: verdict recomputation, critical veto, boundaries
  - end-to-end: exit codes reflect the gated verdict + rejected scores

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
    CFG = {"model": "test-model", "endpoint": "http://127.0.0.1:1/v1"}
    BASE = {"verdict": "pass", "summary": "m", "findings": []}
    CRIT = {"severity": "critical", "rule": "I1", "file": "site.yml", "line": 4,
            "message": "state=latest without pin"}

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

    # ---- unit: finalize rejects missing / non-integer / out-of-range -------
    for good in (0, 70, 100):
        rep = ar.finalize({**BASE, "score": good}, "/tmp", CFG)
        check(f"finalize accepts score {good}", rep["score"] == good)
    for bad, label in ((None, "None (missing)"), ("85", "string '85'"), (85.5, "float 85.5"),
                       (True, "bool True"), (101, "101"), (-5, "-5"), (999, "999 (no clamping)")):
        args = {**BASE}
        if bad is not None:
            args["score"] = bad
        try:
            ar.finalize(args, "/tmp", CFG)
            check(f"finalize rejects {label}", False, "no error raised")
        except ar.ReviewError:
            check(f"finalize rejects {label}", True)

    # ---- unit: apply_pass_score gates on the score, never fails open ------
    rep = {"verdict": "pass", "score": 55}
    out, note = ar.apply_pass_score(rep, 70)
    check("score below threshold flips pass->fail", out["verdict"] == "fail" and note is not None)
    rep = {"verdict": "fail", "score": 85}
    out, note = ar.apply_pass_score(rep, 70)
    check("score above threshold flips fail->pass", out["verdict"] == "pass" and note is not None)
    rep = {"verdict": "pass", "score": 70}
    out, note = ar.apply_pass_score(rep, 70)
    check("score equal to threshold stays pass", out["verdict"] == "pass" and note is None)
    rep = {"verdict": "fail", "score": 69}
    out, note = ar.apply_pass_score(rep, 70)
    check("score one below threshold stays fail", out["verdict"] == "fail" and note is None)

    # missing / invalid scores are rejected, never silently trusted
    for bad in (None, "85", 85.5, True, 101, -1):
        rep = {"verdict": "pass", "score": bad}
        try:
            ar.apply_pass_score(rep, 70)
            check(f"gate rejects invalid score {bad!r}", False, "no error raised")
        except ar.ReviewError:
            check(f"gate rejects invalid score {bad!r}", True)

    # critical findings veto a pass, no matter the score
    rep = {"verdict": "pass", "score": 95, "findings": [CRIT]}
    out, note = ar.apply_pass_score(rep, 70)
    check("critical finding vetoes high score (pass->fail)",
          out["verdict"] == "fail" and note is not None and "critical" in note)
    rep = {"verdict": "fail", "score": 85, "findings": [CRIT]}
    out, note = ar.apply_pass_score(rep, 70)
    check("critical finding never upgraded to pass", out["verdict"] == "fail" and note is None)
    rep = {"verdict": "pass", "score": 95,
           "findings": [{"severity": "warning", "rule": "N1", "message": "w"}]}
    out, note = ar.apply_pass_score(rep, 70)
    check("warnings do not veto a pass", out["verdict"] == "pass" and note is None)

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

    # (e) missing score -> exit 2 (never falls back to the model's verdict)
    p = e2e(tc("c1", "submit_report", {"verdict": "pass", "summary": "m", "findings": []}))
    check("e2e: missing score exits 2", p.returncode == 2, f"got {p.returncode}\n{p.stderr}")
    check("e2e: missing score message logged", "score is required" in p.stderr, p.stderr[-300:])

    # (f) non-integer scores -> exit 2 (string and float)
    p = e2e(tc("c1", "submit_report", {"verdict": "pass", "score": "85", "summary": "m", "findings": []}))
    check("e2e: string score exits 2", p.returncode == 2, f"got {p.returncode}\n{p.stderr}")
    p = e2e(tc("c1", "submit_report", {"verdict": "pass", "score": 85.5, "summary": "m", "findings": []}))
    check("e2e: float score exits 2", p.returncode == 2, f"got {p.returncode}\n{p.stderr}")

    # (g) out-of-range score -> exit 2, never clamped to 100
    p = e2e(tc("c1", "submit_report", {"verdict": "pass", "score": 999, "summary": "m", "findings": []}))
    check("e2e: score 999 exits 2 (not clamped to 100)", p.returncode == 2,
          f"got {p.returncode}\n{p.stderr}")
    check("e2e: out-of-range score message logged", "must be between 0 and 100" in p.stderr,
          p.stderr[-300:])

    # (h) critical finding + high score -> stays FAIL despite score >= threshold
    p = e2e(tc("c1", "submit_report", {"verdict": "pass", "score": 95, "summary": "m",
                                       "findings": [CRIT]}))
    check("e2e: critical finding + score 95 exits 1", p.returncode == 1,
          f"got {p.returncode}\n{p.stderr}")
    check("e2e: critical finding blocks the pass", "VERDICT: FAIL" in p.stdout, p.stdout[:200])
    check("e2e: critical veto note logged", "block a pass" in p.stderr, p.stderr[-300:])

    # (i) model says fail, high score, critical finding -> never upgraded
    p = e2e(tc("c1", "submit_report", {"verdict": "fail", "score": 85, "summary": "m",
                                       "findings": [CRIT]}))
    check("e2e: critical finding never upgraded to pass (exit 1)", p.returncode == 1,
          f"got {p.returncode}\n{p.stderr}")
    check("e2e: verdict stays FAIL with critical + score 85", "VERDICT: FAIL" in p.stdout,
          p.stdout[:200])

    # (j) threshold boundaries: score == threshold passes, threshold-1 fails
    p = e2e(tc("c1", "submit_report", {"verdict": "fail", "score": 70, "summary": "m", "findings": []}))
    check("e2e: score == threshold passes (exit 0)", p.returncode == 0,
          f"got {p.returncode}\n{p.stderr}")
    p = e2e(tc("c1", "submit_report", {"verdict": "pass", "score": 69, "summary": "m", "findings": []}))
    check("e2e: score == threshold-1 fails (exit 1)", p.returncode == 1,
          f"got {p.returncode}\n{p.stderr}")

    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    if failed:
        for name, _, detail in failed:
            print(f"FAILED: {name}\n  {detail}")
        sys.exit(1)


if __name__ == "__main__":
    main()