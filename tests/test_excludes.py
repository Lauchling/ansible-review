#!/usr/bin/env python3
"""Regression tests for exclude-rule enforcement in read_file.

Policy under test: the exclude patterns (config `exclude:` plus DEFAULT_EXCLUDES)
are enforced on the resolved, root-relative path before any direct read, so
excluded content never reaches the LLM — whether the path is given directly,
through an internal '..' segment, or via a symlink alias. list_dir and
search_files apply the same rules to the resolved path.

Covers:
  - Excluder.path_excluded unit checks (direct, nested, ancestor dir)
  - read_file rejects a direct excluded path
  - read_file rejects a nested path under an excluded dir
  - read_file rejects a path with an internal '..' that resolves into an
    excluded dir
  - read_file rejects a symlink alias (file and directory) into an excluded
    target
  - read_file still reads non-excluded files (regression)
  - search_files does not disclose excluded content (direct + symlink)
  - list_dir hides excluded entries and does not leak them via a symlink alias
  - end-to-end: excluded content never appears in the message dump / stdout

Run:  python3 tests/test_excludes.py
"""
import importlib.util
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_logging import MockLLM, run_tool, tc  # noqa: E402

TOOL = str(Path(__file__).resolve().parent.parent / "ansible_review.py")

RESULTS = []

SECRET_TOKEN = "***"
DEEP_TOKEN="***"
VAULT_VALUE = "s3cret-value"
NORMAL_LINE = "state: latest"

# Dummy key quoted: plain scalars cannot start with '*' (YAML alias indicator),
# so the fixture stays valid under PyYAML as well as the fallback parser.
EXCLUDE_CFG = """model: test-model
endpoint: http://127.0.0.1:{port}/v1
api_key: "***"
rules: rules.md
max_turns: 30
exclude:
  - "secrets/*"
  - "inventory/*secret*"
"""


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


def make_fixture(root):
    """Root with an excluded secrets/ tree, an excluded-by-name file, normal
    files, and symlink aliases into the excluded tree."""
    (root / "secrets" / "nested").mkdir(parents=True)
    (root / "inventory" / "group_vars").mkdir(parents=True)
    (root / "site.yml").write_text(f"{NORMAL_LINE}\n", encoding="utf-8")
    (root / "secrets" / "token.txt").write_text(f"{SECRET_TOKEN}\n", encoding="utf-8")
    (root / "secrets" / "nested" / "deep.txt").write_text(f"{DEEP_TOKEN}\n", encoding="utf-8")
    (root / "inventory" / "group_vars" / "vault_secret.yml").write_text(f"vault: {VAULT_VALUE}\n",
                                                                        encoding="utf-8")
    (root / "inventory" / "hosts").write_text("web1\nweb2\n", encoding="utf-8")
    (root / "rules.md").write_text("# Rules\n\n- I1: no latest without a pin.\n", encoding="utf-8")
    # Symlink aliases into the excluded tree (skipped if the fs lacks symlinks).
    try:
        os.symlink("secrets/token.txt", root / "alias_file.txt")
        os.symlink("secrets", root / "alias_dir")
    except OSError:
        pass


def read_result(te, rel):
    """Call read_file; return (raised, message). raised=True on ReviewError."""
    try:
        return False, te.read_file({"path": rel})
    except Exception as e:  # ReviewError
        return True, str(e)


def unit_tests(ar):
    excluded = ar.make_excluder({"exclude": ["secrets/*", "inventory/*secret*"]})

    # ---- Excluder.path_excluded -------------------------------------------
    check("path_excluded: direct excluded file", excluded.path_excluded("secrets/token.txt"))
    check("path_excluded: nested under excluded dir", excluded.path_excluded("secrets/nested/deep.txt"))
    check("path_excluded: pattern match on nested file",
          excluded.path_excluded("inventory/group_vars/vault_secret.yml"))
    check("path_excluded: normal file not excluded", not excluded.path_excluded("site.yml"))
    check("path_excluded: normal nested file not excluded", not excluded.path_excluded("inventory/hosts"))

    # A bare-name pattern excludes the directory itself and everything under it.
    excl_dir = ar.make_excluder({"exclude": ["secrets"]})
    check("path_excluded: dir-name pattern excludes the dir itself", excl_dir.path_excluded("secrets"))
    check("path_excluded: dir-name pattern excludes children", excl_dir.path_excluded("secrets/token.txt"))
    check("path_excluded: dir-name pattern excludes grandchildren",
          excl_dir.path_excluded("secrets/nested/deep.txt"))
    check("path_excluded: dir-name pattern spares other dirs", not excl_dir.path_excluded("inventory/hosts"))

    with tempfile.TemporaryDirectory(prefix="ar-excl-") as tmp:
        root = Path(tmp)
        make_fixture(root)
        te = ar.ToolExecutor(root, excluded)

        # ---- read_file: direct / nested / '..' / symlink aliases ------------
        raised, msg = read_result(te, "secrets/token.txt")
        check("read_file: direct excluded path rejected", raised and SECRET_TOKEN not in msg, msg)
        raised, msg = read_result(te, "secrets/nested/deep.txt")
        check("read_file: nested excluded path rejected", raised and DEEP_TOKEN not in msg, msg)
        raised, msg = read_result(te, "secrets/../secrets/token.txt")
        check("read_file: internal '..' into excluded rejected", raised and SECRET_TOKEN not in msg, msg)
        raised, msg = read_result(te, "inventory/../secrets/token.txt")
        check("read_file: '..' detour into excluded rejected", raised and SECRET_TOKEN not in msg, msg)
        raised, msg = read_result(te, "inventory/group_vars/vault_secret.yml")
        check("read_file: pattern-matched nested file rejected", raised and VAULT_VALUE not in msg, msg)
        if (root / "alias_file.txt").is_symlink():
            raised, msg = read_result(te, "alias_file.txt")
            check("read_file: symlink file alias rejected", raised and SECRET_TOKEN not in msg, msg)
        if (root / "alias_dir").is_symlink():
            raised, msg = read_result(te, "alias_dir/token.txt")
            check("read_file: symlink dir alias rejected", raised and SECRET_TOKEN not in msg, msg)
            raised, msg = read_result(te, "alias_dir/nested/deep.txt")
            check("read_file: symlink dir alias nested rejected", raised and DEEP_TOKEN not in msg, msg)

        # ---- read_file: non-excluded still readable (regression) -----------
        raised, msg = read_result(te, "site.yml")
        check("read_file: non-excluded file readable", not raised and NORMAL_LINE in msg, msg)
        raised, msg = read_result(te, "inventory/hosts")
        check("read_file: non-excluded nested file readable", not raised and "web1" in msg, msg)

        # ---- search_files: no excluded content -----------------------------
        out = te.search_files({"pattern": "TOKEN", "path": "."})
        check("search_files: excluded token not disclosed", SECRET_TOKEN not in out, out)
        out = te.search_files({"pattern": "s3cret", "path": "."})
        check("search_files: excluded vault value not disclosed", VAULT_VALUE not in out, out)
        out = te.search_files({"pattern": "state: latest", "path": "."})
        check("search_files: normal content still found", NORMAL_LINE in out, out)

        # ---- list_dir: excluded entries hidden -----------------------------
        listing = te.list_dir({"path": "secrets"})
        check("list_dir: excluded dir contents hidden", "token.txt" not in listing, listing)
        if (root / "alias_dir").is_symlink():
            listing = te.list_dir({"path": "alias_dir"})
            check("list_dir: symlink dir alias leaks no excluded names", "token.txt" not in listing, listing)


def e2e_no_leak():
    """Full run: reading an excluded path must not put its content anywhere."""
    mock = MockLLM([
        tc("c1", "read_file", {"path": "secrets/token.txt"}),
        tc("c2", "submit_report", {"verdict": "pass", "score": 90, "summary": "clean", "findings": []}),
    ])
    try:
        with tempfile.TemporaryDirectory(prefix="ar-excl-e2e-") as tmp:
            root = Path(tmp)
            make_fixture(root)
            (root / "test.yaml").write_text(EXCLUDE_CFG.format(port=mock.port), encoding="utf-8")
            p = run_tool(root, ["--dump-messages", "messages.json"])
            check("e2e: exit 0 (pass verdict)", p.returncode == 0, f"got {p.returncode}\n{p.stderr[-400:]}")
            check("e2e: stdout free of secret", SECRET_TOKEN not in p.stdout, p.stdout[:200])
            dump_path = root / "messages.json"
            if dump_path.is_file():
                dump_text = dump_path.read_text(encoding="utf-8")
                check("e2e: message dump free of secret", SECRET_TOKEN not in dump_text)
                msgs = json.loads(dump_text)
                tool_results = " ".join(str(m.get("content")) for m in msgs if m.get("role") == "tool")
                check("e2e: read_file tool result is the excluded error",
                      "path excluded from review" in tool_results, tool_results[:200])
            else:
                check("e2e: message dump written", False, "messages.json missing")
    finally:
        mock.stop()


def main():
    ar = load_tool()
    unit_tests(ar)
    e2e_no_leak()

    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    if failed:
        for name, _, detail in failed:
            print(f"FAILED: {name}\n  {detail}")
        sys.exit(1)


if __name__ == "__main__":
    main()