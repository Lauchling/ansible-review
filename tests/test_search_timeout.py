#!/usr/bin/env python3
"""Tests for bounded execution of model-supplied search regexes.

search_files compiles and applies an LLM-supplied regex to every line of
every file under the review root (files up to 2 MB). A catastrophic
backtracking pattern can burn CPU unboundedly and the configured LLM request
timeout does not cover tool execution, so the harness must bound each search:

  - static pattern limits (length cap, nested-quantifier rejection) with
    immediate, useful feedback returned to the model;
  - a hard wall-clock execution timeout, enforced by running the scan in a
    child process that is SIGKILLed when it exceeds the bound.

Isolation: every check that could hang (the backtracking fixtures) runs in a
separate process group via run_search_subprocess(). If the bound ever
regresses, the test kills that process group at the cap and fails — the test
process itself can never hang.

Run:  python3 tests/test_search_timeout.py
"""
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

TOOL = str(Path(__file__).resolve().parent.parent / "ansible_review.py")
RESULTS = []

# Test-level caps for the hang fixtures. The tool's own bound inside the
# fixture is 1.0s / 2.0s (search_timeout); these caps only guard against a
# regression where the tool fails to bound the search at all.
TIGHT_BOUND_CAP = 20.0
HANG_FIXTURE_CAP = 30.0

# Two fixture shapes, exercising both defenses:
#  - HANG_PATTERN passes the static detector (no nested quantifier) but is
#    exponential: (a|aa|aaa)+$ against a 40-char run of 'a' followed by '!'
#    explores ~1.83^40 compositions before failing — it must be killed by the
#    execution timeout, not by the detector.
#  - STATIC_REJECT_PATTERN is the canonical nested-quantifier shape and must
#    be rejected statically, before any scan runs.
HANG_PATTERN = "(a|aa|aaa)+$"
HANG_LINE = "a" * 40 + "!"
STATIC_REJECT_PATTERN = "(a+)+$"

# Child-process script: loads the tool, runs ONE search_files call with the
# given root/timeout/pattern (all via argv), prints the result to stdout.
SEARCH_CHILD = (
    "import importlib.util, sys\n"
    "spec = importlib.util.spec_from_file_location('ar_under_test', sys.argv[1])\n"
    "ar = importlib.util.module_from_spec(spec)\n"
    "spec.loader.exec_module(ar)\n"
    "tools = ar.ToolExecutor(sys.argv[2], ar.make_excluder({}), "
    "search_timeout=float(sys.argv[3]))\n"
    "print(tools.search_files({'pattern': sys.argv[4]}))\n"
)

DANGEROUS_PATTERNS = [
    "(a+)+", "(a*)*", "(a+)+b", "((a+))+", r"(\d{2,})+", "(a{1,9})+", "([a-z]*)*",
]
SAFE_PATTERNS = [
    r"(foo|bar)+", r"a{2,}", r"(\w+)", "[a-z]+", "(a)?", "([a-z]+)", "(?:abc)+", r"(\d+)",
    "(a+b+)",  # two independent quantifiers in one group: linear, not dangerous
    "[(]+",    # parens inside a character class: not a group at all
]


def check(name, cond, detail=""):
    RESULTS.append((name, cond, detail))
    print(f"{'PASS' if cond else 'FAIL'}: {name}" + (f" — {detail}" if not cond and detail else ""))


def load_tool():
    import importlib.util
    spec = importlib.util.spec_from_file_location("ar_under_test", TOOL)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load tool module from {TOOL}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def make_tree(tmp, files):
    root = Path(tmp)
    for rel, content in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    return root


def run_search_subprocess(root, pattern, timeout, cap):
    """Run one search_files call in a separate process; return
    (killed, elapsed, stdout, stderr).

    The child runs in its own session (POSIX); on cap expiry the whole
    process group is SIGKILLed, so even a hung grandchild cannot outlive the
    test. The test process itself is never exposed to the regex.
    """
    argv = [sys.executable, "-c", SEARCH_CHILD, TOOL, str(root), str(timeout), pattern]
    kwargs = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "text": True}
    if os.name == "posix":
        kwargs["start_new_session"] = True
    t0 = time.monotonic()
    proc = subprocess.Popen(argv, **kwargs)
    try:
        out, err = proc.communicate(timeout=cap)
        return False, time.monotonic() - t0, out, err
    except subprocess.TimeoutExpired:
        if os.name == "posix":
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                proc.kill()
        else:
            proc.kill()
        proc.communicate()
        return True, time.monotonic() - t0, "", ""


# ---------------------------------------------------------------------------
# Normal searches still work
# ---------------------------------------------------------------------------

def test_normal_search_still_works(ar):
    with tempfile.TemporaryDirectory() as tmp:
        root = make_tree(tmp, {
            "site.yml": "- hosts: all\n  tasks:\n    - name: demo\n      debug:\n        msg: hello\n",
            "vars.yml": "api_key: \"dummy\"\n",
        })
        tools = ar.ToolExecutor(root, ar.make_excluder({}))
        out = tools.search_files({"pattern": "tasks:"})
        check("normal search: finds matching line", "site.yml:2" in out and "tasks:" in out, out)
        out = tools.search_files({"pattern": "(debug|tasks):"})
        check("normal search: alternation group not rejected",
              "site.yml:2" in out and "site.yml:4" in out, out)
        out = tools.search_files({"pattern": "api_key", "path": "."})
        check("normal search: path argument honored", "vars.yml:1" in out, out)
        out = tools.search_files({"pattern": "zzz-no-such-token"})
        check("normal search: no match returns (no matches)", out == "(no matches)", out)


# ---------------------------------------------------------------------------
# Invalid regex feedback is preserved
# ---------------------------------------------------------------------------

def test_invalid_regex_feedback(ar):
    with tempfile.TemporaryDirectory() as tmp:
        root = make_tree(tmp, {"a.yml": "hello\n"})
        tools = ar.ToolExecutor(root, ar.make_excluder({}))
        out = tools.search_files({"pattern": "("})
        check("invalid regex: returns feedback string", out.startswith("invalid regex:"), out)
        out = tools.search_files({"pattern": "[a-z"})
        check("invalid regex: unclosed class feedback", out.startswith("invalid regex:"), out)


# ---------------------------------------------------------------------------
# Static pattern limits
# ---------------------------------------------------------------------------

def test_pattern_length_limit(ar):
    with tempfile.TemporaryDirectory() as tmp:
        root = make_tree(tmp, {"a.yml": "hello\n"})
        tools = ar.ToolExecutor(root, ar.make_excluder({}))
        limit = ar.MAX_SEARCH_PATTERN_LEN
        out = tools.search_files({"pattern": "a" * (limit + 1)})
        check("length limit: overlong pattern rejected",
              "too long" in out and str(limit) in out, out)
        out = tools.search_files({"pattern": "a" * limit})
        check("length limit: pattern at limit accepted", out == "(no matches)", out)


def test_nested_quantifier_detection(ar):
    for pat in DANGEROUS_PATTERNS:
        got = ar._nested_quantifier_match(pat)
        check(f"nested-quantifier detected: {pat!r}", got is not None, f"got={got!r}")
    for pat in SAFE_PATTERNS:
        got = ar._nested_quantifier_match(pat)
        check(f"safe pattern not flagged: {pat!r}", got is None, f"got={got!r}")
    # The rejection must reach the model with the offending snippet.
    with tempfile.TemporaryDirectory() as tmp:
        root = make_tree(tmp, {"a.yml": "hello\n"})
        tools = ar.ToolExecutor(root, ar.make_excluder({}))
        out = tools.search_files({"pattern": "(a+)+"})
        check("nested-quantifier rejection returned to model",
              "rejected" in out and "(a+)+" in out, out)


def test_tool_schema_documents_limits(ar):
    schema = next(t for t in ar.TOOL_SCHEMAS if t["function"]["name"] == "search_files")
    desc = schema["function"]["parameters"]["properties"]["pattern"]["description"]
    check("tool schema states the length limit", str(ar.MAX_SEARCH_PATTERN_LEN) in desc, desc)
    check("tool schema warns about nested quantifiers", "(a+)+" in desc, desc)


# ---------------------------------------------------------------------------
# Timeout bound
# ---------------------------------------------------------------------------

def test_executor_timeout_attribute(ar):
    with tempfile.TemporaryDirectory() as tmp:
        root = make_tree(tmp, {"a.yml": "hello\n"})
        tools = ar.ToolExecutor(root, ar.make_excluder({}))
        check("executor: default timeout attribute",
              tools.search_timeout == ar.DEFAULT_SEARCH_TIMEOUT, str(tools.search_timeout))
        tools = ar.ToolExecutor(root, ar.make_excluder({}), search_timeout=3.5)
        check("executor: explicit timeout attribute", tools.search_timeout == 3.5,
              str(tools.search_timeout))


def test_search_timeout_config(ar):
    for bad in [0, -5, "abc", True]:
        try:
            ar.validate_config({"search_timeout": bad})
            ok, msg = False, "no error raised"
        except ar.ReviewError as e:
            ok, msg = True, str(e)
        check(f"validate_config rejects search_timeout={bad!r}", ok, msg)
    for good in [1, 2.5, "10"]:
        try:
            ar.validate_config({"search_timeout": good})
            ok, msg = True, ""
        except ar.ReviewError as e:
            ok, msg = False, str(e)
        check(f"validate_config accepts search_timeout={good!r}", ok, msg)


def test_static_rejection_fast(ar):
    # The canonical nested-quantifier shape must be rejected statically,
    # before any scan runs — fast, with the offending snippet in the message.
    # Isolated in a subprocess: if the detector ever regresses, the fixture
    # would hang, and the cap below fails the test instead of the test process.
    with tempfile.TemporaryDirectory() as tmp:
        root = make_tree(tmp, {"bomb.yml": HANG_LINE + "\n"})
        killed, elapsed, out, err = run_search_subprocess(root, STATIC_REJECT_PATTERN, 5.0, 15.0)
        check("static rejection: subprocess terminated", not killed,
              f"killed after {elapsed:.1f}s")
        if not killed:
            check("static rejection: message returned",
                  "rejected pattern" in out and "(a+)+" in out,
                  f"out={out!r} err={err[-300:]}")
            check("static rejection: no scan performed (fast)", elapsed < 5.0,
                  f"elapsed={elapsed:.2f}s")


def test_timeout_bound_honored(ar):
    # A valid-but-exponential pattern with a tight bound must return the
    # timeout message near the bound instead of running forever. Isolated in
    # a subprocess so a regression can never hang the test process.
    with tempfile.TemporaryDirectory() as tmp:
        root = make_tree(tmp, {"bomb.yml": HANG_LINE + "\n"})
        killed, elapsed, out, err = run_search_subprocess(root, HANG_PATTERN, 1.0, TIGHT_BOUND_CAP)
        check("tight bound: subprocess terminated", not killed, f"elapsed={elapsed:.1f}s")
        if not killed:
            check("tight bound: timeout message returned", "timed out" in out,
                  f"out={out!r} err={err[-300:]}")
            check("tight bound: returned near the 1s bound", elapsed < 8.0,
                  f"elapsed={elapsed:.1f}s")


def test_catastrophic_backtracking_isolated(ar):
    # Acceptance fixture: (a|aa|aaa)+$ against a 40-char run of 'a' followed
    # by '!' passes the static detector (no nested quantifier) but explores
    # ~1.83^40 compositions — the search must terminate within the tool's
    # bound (2s here) via the execution timeout. The whole run happens in a
    # separate process group: if the bound ever regresses, the test kills it
    # at HANG_FIXTURE_CAP and fails instead of hanging.
    with tempfile.TemporaryDirectory() as tmp:
        root = make_tree(tmp, {"bomb.yml": HANG_LINE + "\n"})
        killed, elapsed, out, err = run_search_subprocess(root, HANG_PATTERN, 2.0, HANG_FIXTURE_CAP)
        check("hang fixture: subprocess terminated within cap", not killed,
              f"killed after {elapsed:.1f}s (cap {HANG_FIXTURE_CAP}s)")
        if not killed:
            check("hang fixture: timeout message returned", "timed out" in out,
                  f"out={out!r} err={err[-300:]}")
            check("hang fixture: terminated near the 2s bound", elapsed < 10.0,
                  f"elapsed={elapsed:.1f}s")


# ---------------------------------------------------------------------------

def main():
    ar = load_tool()
    tests = [
        test_normal_search_still_works,
        test_invalid_regex_feedback,
        test_pattern_length_limit,
        test_nested_quantifier_detection,
        test_static_rejection_fast,
        test_tool_schema_documents_limits,
        test_executor_timeout_attribute,
        test_search_timeout_config,
        test_timeout_bound_honored,
        test_catastrophic_backtracking_isolated,
    ]
    for test_fn in tests:
        try:
            test_fn(ar)
        except Exception as e:  # noqa: BLE001 — a raising test must still report, not crash
            check(f"{test_fn.__name__} raised", False, f"{type(e).__name__}: {e}")

    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    if failed:
        for name, _, detail in failed:
            print(f"FAILED: {name}\n  {detail}")
        sys.exit(1)


if __name__ == "__main__":
    main()