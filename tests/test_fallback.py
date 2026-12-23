#!/usr/bin/env python3
"""Tests for config/rules fallback behaviour.

Covers:
  - config fallback: cwd -> ~/.config -> script folder
  - rules fallback: repo rules.md used when the working dir has none
  - merge: local + repo rules combined, local wins on duplicate ids

Run:  python3 tests/test_fallback.py
"""
import importlib.util
import os
import subprocess
import sys
import tempfile
from pathlib import Path

TOOL = str(Path(__file__).resolve().parent.parent / "ansible_review.py")
REPO_DIR = Path(TOOL).parent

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


def run_tool(root, env=None, args_extra=None):
    """Run the tool WITHOUT --config so the fallback logic is exercised."""
    cmd = [sys.executable, TOOL] + (args_extra or [])
    e = dict(os.environ)
    e.pop("NO_COLOR", None)
    if env:
        e.update(env)
    return subprocess.run(cmd, cwd=str(root), capture_output=True, text=True,
                          timeout=60, env=e)


def main():
    ar = load_tool()

    # ---- unit: bundled_config_path finds the shipped config -----------------
    bundled = ar.bundled_config_path()
    check("bundled_config_path returns the shipped config",
          bundled is not None and Path(bundled).is_file(),
          f"got {bundled}")
    check("bundled config is next to the script",
          bundled is not None and Path(bundled).parent == REPO_DIR,
          f"got {bundled}")

    # ---- unit: combine_rules — local wins on duplicate ids ------------------
    local = (
        "# Rules\n\n"
        "## Simplicity\n"
        "- SIM1: local override wins.\n"
        "- LOC1: local-only rule.\n"
    )
    repo = (
        "# Repo Rules\n\n"
        "## Simplicity\n"
        "- SIM1: repo version (should lose).\n"
        "- SIM2: repo-only rule.\n"
        "## Style\n"
        "- ST1: repo style rule.\n"
    )
    merged = ar.combine_rules(local, repo)
    check("merge keeps local duplicate id text", "local override wins" in merged)
    check("merge drops repo duplicate id text", "repo version (should lose)" not in merged)
    check("merge keeps local-only rule", "LOC1" in merged)
    check("merge keeps repo-only rule in same section", "SIM2" in merged)
    check("merge appends repo-only section", "ST1" in merged)
    # Local section order first, then repo-only sections.
    check("merge puts local section before repo-only section",
          merged.index("Simplicity") < merged.index("Style"))

    # ---- unit: combine_rules — section-less local still suppresses dupes ----
    flat_local = "# Rules\n\n- I1: flat local rule.\n"
    flat_repo = "# Repo\n\n## Idempotency\n- I1: repo dupe.\n- I2: repo unique.\n"
    flat_merged = ar.combine_rules(flat_local, flat_repo)
    check("flat local suppresses repo duplicate id", "flat local rule" in flat_merged
          and "repo dupe" not in flat_merged)
    check("flat local keeps repo unique rule", "I2" in flat_merged)

    # ---- integration: config fallback to the script folder ------------------
    with tempfile.TemporaryDirectory(prefix="ar-fb-") as tmp:
        root = Path(tmp)
        fake_home = root / "home"
        fake_home.mkdir()
        # Empty review root: no config, no rules.md. HOME points at an empty dir
        # so ~/.config/ansible-review/config.yaml cannot interfere.
        env = {"HOME": str(fake_home), "USERPROFILE": str(fake_home)}
        p = run_tool(root, env=env)
        out = p.stdout + p.stderr
        check("fallback: exit 2 (placeholder endpoint not set)", p.returncode == 2,
              f"got {p.returncode}\n{out}")
        check("fallback: uses script-folder config",
              str(REPO_DIR / "ansible-review.yaml") in out, out)
        check("fallback: uses script-folder rules.md",
              str(REPO_DIR / "rules.md") in out, out)
        check("fallback: reports missing endpoint", "endpoint' is required" in out, out)

    # ---- integration: working-dir config wins over the script folder --------
    with tempfile.TemporaryDirectory(prefix="ar-fb-") as tmp:
        root = Path(tmp)
        fake_home = root / "home"
        fake_home.mkdir()
        # Dummy key quoted: plain scalars cannot start with '*' (alias).
        (root / "ansible-review.yaml").write_text(
            "model: local-model\nendpoint: http://127.0.0.1:9/v1\n"
            "api_key: \"***\"\nrules: rules.md\nmax_turns: 1\n", encoding="utf-8")
        env = {"HOME": str(fake_home), "USERPROFILE": str(fake_home)}
        p = run_tool(root, env=env)
        out = p.stdout + p.stderr
        check("cwd config wins: uses working-dir config",
              str(root / "ansible-review.yaml") in out, out)
        check("cwd config wins: does not use script-folder config",
              str(REPO_DIR / "ansible-review.yaml") not in out, out)

    # ---- integration: rules fallback when working dir has no rules.md -------
    with tempfile.TemporaryDirectory(prefix="ar-fb-") as tmp:
        root = Path(tmp)
        fake_home = root / "home"
        fake_home.mkdir()
        # A config that points at a missing rules file; the repo rules.md must
        # be used instead. Endpoint left blank so we fail fast after rules load.
        # Dummy key quoted: plain scalars cannot start with '*' (alias).
        (root / "ansible-review.yaml").write_text(
            "model: m\nendpoint: http://127.0.0.1:9/v1\napi_key: \"***\"\n"
            "rules: does-not-exist.md\nmax_turns: 1\n", encoding="utf-8")
        env = {"HOME": str(fake_home), "USERPROFILE": str(fake_home)}
        p = run_tool(root, env=env)
        out = p.stdout + p.stderr
        check("rules fallback: uses script-folder rules.md",
              str(REPO_DIR / "rules.md") in out, out)
        check("rules fallback: loads the repo rule count",
              "rules loaded:" in out, out)

    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    if failed:
        for name, _, detail in failed:
            print(f"FAILED: {name}\n  {detail}")
        sys.exit(1)


if __name__ == "__main__":
    main()