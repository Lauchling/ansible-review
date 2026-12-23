#!/usr/bin/env python3
"""Tests for build_tree's symlink policy.

Policy under test: build_tree never follows symlinks. Every link is shown
as a leaf annotated with its raw target ("name -> target"); unresolvable
links (broken, or cycling through other links) are annotated "(broken)".
Nothing outside the review root is listed or stat'ed, so no external
directory names or file sizes can enter the tree embedded in the LLM prompt.

Covers:
  - external directory symlinks: link shown, external contents never listed
  - in-root directory symlinks: shown as links, target recursed exactly once
  - cycles (mutual and self): tree terminates, each link listed once
  - broken links: annotated "(broken)"
  - file symlinks: shown as links without size; real files keep "(N bytes)"
  - excludes still apply; max_entries truncation still works
  - end-to-end: the dumped prompt contains no external metadata

Run:  python3 tests/test_tree_symlinks.py
"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_logging import TOOL, MockLLM, make_fixture, write_config, tc  # noqa: E402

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


EXTERNAL_NAME = "external-secret-file.yml"
EXTERNAL_SIZE = 424242  # distinctive size that must never appear in the tree


def make_symlink_fixture(root):
    """Root fixture plus symlinks pointing in-root, out-of-root, cyclic, broken."""
    make_fixture(root)  # roles/web/tasks/main.yml, inventory/hosts, site.yml, rules.md
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("[core]\n", encoding="utf-8")

    # Sibling directory OUTSIDE the review root, with distinctive content.
    outside = root.parent / "outside"
    outside.mkdir()
    (outside / EXTERNAL_NAME).write_bytes(b"x" * EXTERNAL_SIZE)
    (outside / "nested").mkdir()
    (outside / "nested" / "inner.txt").write_text("inner\n", encoding="utf-8")

    os.symlink(str(outside), root / "link-to-external")
    os.symlink("../outside", root / "link-rel-external")
    os.symlink("roles", root / "link-in-root")
    os.symlink("loop-b", root / "loop-a")
    os.symlink("loop-a", root / "loop-b")
    os.symlink(".", root / "loop-self")
    os.symlink("../does-not-exist-xyz", root / "broken-rel")
    os.symlink("/nonexistent-xyz-12345", root / "broken-abs")
    os.symlink("site.yml", root / "file-link")
    os.symlink("../outside/" + EXTERNAL_NAME, root / "file-link-ext")
    return outside


def main():
    ar = load_tool()
    excluded = ar.make_excluder({})

    with tempfile.TemporaryDirectory(prefix="ar-sym-") as tmp:
        base = Path(tmp)
        root = base / "fixture"
        root.mkdir()
        make_symlink_fixture(root)
        outside = base / "outside"

        tree = ar.build_tree(root, excluded)
        lines = tree.splitlines()

        # ---- external directory symlinks ----------------------------------
        check("external dir link shown with raw target",
              f"link-to-external -> {outside}" in lines, tree)
        check("relative external dir link shown with raw target",
              "link-rel-external -> ../outside" in lines, tree)
        check("external file name only in its own link annotation",
              all(EXTERNAL_NAME not in ln or " -> " in ln for ln in lines), tree)
        check("no external dir name in tree",
              all("nested" not in ln or " -> " in ln for ln in lines), tree)
        check("no external file size in tree", f"{EXTERNAL_SIZE} bytes" not in tree, tree)
        check("external contents never listed",
              not any("inner.txt" in ln for ln in lines), tree)
        check("only one line mentions the external path",
              sum(1 for ln in lines if str(outside) in ln) == 1, tree)

        # ---- in-root directory symlinks ------------------------------------
        check("in-root dir link shown, not recursed",
              "link-in-root -> roles" in lines, tree)
        check("in-root target listed exactly once",
              sum(1 for ln in lines if ln == "roles/") == 1
              and len([ln for ln in lines if ln.startswith("roles/") and ln != "roles/"]) == 3,
              tree)
        check("real file still shows size",
              any(ln.startswith("site.yml  (") and ln.endswith(" bytes)") for ln in lines), tree)

        # ---- cycles ----------------------------------------------------------
        check("mutual cycle links terminate and are listed once each",
              sum(1 for ln in lines if ln.startswith("loop-a")) == 1
              and sum(1 for ln in lines if ln.startswith("loop-b")) == 1, tree)
        check("self-cycle link listed",
              any(ln.startswith("loop-self -> .") for ln in lines), tree)
        check("tree stays bounded with cycles present", len(lines) < 40, f"{len(lines)} lines")

        # ---- broken links -----------------------------------------------------
        check("broken relative link annotated",
              "broken-rel -> ../does-not-exist-xyz (broken)" in lines, tree)
        check("broken absolute link annotated",
              "broken-abs -> /nonexistent-xyz-12345 (broken)" in lines, tree)

        # ---- file symlinks -----------------------------------------------------
        check("in-root file link shown without size",
              "file-link -> site.yml" in lines, tree)
        check("external file link shown without size",
              f"file-link-ext -> ../outside/{EXTERNAL_NAME}" in lines, tree)
        check("symlinks carry no byte counts",
              not any(" -> " in ln and "bytes" in ln for ln in lines), tree)

        # ---- ordering + excludes + truncation -----------------------------------
        check("symlinks sorted after files",
              next(i for i, ln in enumerate(lines) if ln.startswith("site.yml"))
              < next(i for i, ln in enumerate(lines) if ln.startswith("link-to-external")), tree)
        check("excluded dirs still skipped", ".git" not in tree, tree)

        small = ar.build_tree(root, excluded, max_entries=3)
        check("max_entries truncation still works",
              small.splitlines()[-1] == "... (tree truncated at 3 entries)", small)

        # ---- end-to-end: the prompt tree must not contain external metadata ----
        # Script goes straight to submit so the tool-result channel (list_dir
        # etc.) is not exercised here; that is covered by its own tests.
        script = [tc("c9", "submit_report", {
            "verdict": "pass", "score": 55, "summary": "m", "findings": []})]
        mock = MockLLM(script)
        try:
            write_config(root, mock.port)
            p = subprocess.run(
                [sys.executable, TOOL, "--config", "test.yaml",
                 "--no-color", "--dump-messages", "dump.json"],
                cwd=str(root), capture_output=True, text=True, timeout=60)
        finally:
            mock.stop()
        check("e2e: exit code 1 (pass verdict below default gate)", p.returncode == 1,
              f"got {p.returncode}\n{p.stderr[-400:]}")
        dump_path = root / "dump.json"
        if dump_path.is_file():
            messages = json.loads(dump_path.read_text(encoding="utf-8"))
            prompt_text = "\n".join(str(m.get("content") or "") for m in messages)
            prompt_lines = prompt_text.splitlines()
            check("e2e: prompt tree shows the link",
                  any("link-to-external -> " in ln for ln in prompt_lines), prompt_text[:500])
            check("e2e: external file name only in link annotations",
                  all(EXTERNAL_NAME not in ln or " -> " in ln for ln in prompt_lines))
            check("e2e: prompt has no external file size", f"{EXTERNAL_SIZE} bytes" not in prompt_text)
            check("e2e: prompt has no external dir name",
                  all("nested/" not in ln for ln in prompt_lines))
        else:
            check("e2e: message dump written", False, "dump.json missing")

    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    if failed:
        for name, _, detail in failed:
            print(f"FAILED: {name}\n  {detail}")
        sys.exit(1)


if __name__ == "__main__":
    main()