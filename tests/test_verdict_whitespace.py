#!/usr/bin/env python3
"""Tests for verdict normalization in finalize().

Policy under test:
  - the submitted verdict is normalized with strip().lower() before
    validation, so 'pass ', ' fail' and 'PASS' are accepted as
    'pass'/'fail' instead of aborting the review with exit 2;
  - empty, whitespace-only, and unknown verdicts are still rejected;
  - the normalized verdict is what lands in the report and drives the
    exit code (0=pass, 1=fail, 2=error).

Covers:
  - finalize: whitespace-padded pass/fail, mixed case, empty values,
    invalid strings
  - end-to-end: exit codes reflect the normalized verdict; invalid
    verdicts still exit 2

Run:  python3 tests/test_verdict_whitespace.py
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
    BASE = {"summary": "m", "findings": [], "score": 85}

    # ---- unit: finalize normalizes surrounding whitespace and case ---------
    for raw, want in (("pass ", "pass"), (" fail", "fail"), ("\tpass\n", "pass"),
                      ("  fail  ", "fail"), (" PASS ", "pass"), ("Fail", "fail"),
                      ("pass", "pass"), ("fail", "fail")):
        try:
            rep = ar.finalize({**BASE, "verdict": raw}, "/tmp", CFG)
            check(f"finalize normalizes {raw!r} -> {want!r}", rep["verdict"] == want,
                  f"got {rep['verdict']!r}")
        except ar.ReviewError as e:
            check(f"finalize normalizes {raw!r} -> {want!r}", False, str(e))

    # ---- unit: finalize still rejects empty / whitespace-only / unknown ----
    for bad, label in (("", "empty string"), ("   ", "whitespace only"),
                       ("maybe", "unknown 'maybe'"), ("pass fail", "two words"),
                       ("ok", "'ok'"), (None, "None (missing)"), (123, "int 123")):
        args = dict(BASE)
        if bad is not None:
            args["verdict"] = bad
        try:
            ar.finalize(args, "/tmp", CFG)
            check(f"finalize rejects {label}", False, "no error raised")
        except ar.ReviewError:
            check(f"finalize rejects {label}", True)

    # ---- end-to-end: normalized verdict drives the exit code ---------------
    def e2e(verdict, score):
        with tempfile.TemporaryDirectory(prefix="ar-vw-") as tmp:
            root = Path(tmp)
            make_fixture(root)
            mock = MockLLM([tc("c1", "submit_report",
                               {"verdict": verdict, "score": score, "summary": "m",
                                "findings": []})])
            try:
                write_config(root, mock.port)
                return run(root)
            finally:
                mock.stop()

    p = e2e("pass ", 85)
    check("e2e: 'pass ' exits 0", p.returncode == 0, f"got {p.returncode}\n{p.stderr}")
    check("e2e: 'pass ' renders VERDICT: PASS", "VERDICT: PASS" in p.stdout, p.stdout[:200])

    p = e2e(" fail", 55)
    check("e2e: ' fail' exits 1", p.returncode == 1, f"got {p.returncode}\n{p.stderr}")
    check("e2e: ' fail' renders VERDICT: FAIL", "VERDICT: FAIL" in p.stdout, p.stdout[:200])

    p = e2e("PASS", 85)
    check("e2e: 'PASS' exits 0", p.returncode == 0, f"got {p.returncode}\n{p.stderr}")
    check("e2e: 'PASS' renders VERDICT: PASS", "VERDICT: PASS" in p.stdout, p.stdout[:200])

    p = e2e("maybe", 85)
    check("e2e: unknown verdict exits 2", p.returncode == 2, f"got {p.returncode}\n{p.stderr}")
    check("e2e: unknown verdict message logged",
          "verdict must be 'pass' or 'fail'" in p.stderr, p.stderr[-300:])

    p = e2e("", 85)
    check("e2e: empty verdict exits 2", p.returncode == 2, f"got {p.returncode}\n{p.stderr}")

    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    if failed:
        for name, _, detail in failed:
            print(f"FAILED: {name}\n  {detail}")
        sys.exit(1)


if __name__ == "__main__":
    main()