#!/usr/bin/env python3
"""Regression tests for the search_files symlink sandbox policy.

Policy under test (identical for read_file and search_files): a file is only
read when its fully-resolved path stays inside the review root. A symlink
whose target resolves outside the root is never read — read_file rejects it,
search_files skips it — so no content from outside the root can reach the
LLM through either tool. In-root symlinks remain fully readable/searchable.

Covers:
  - external file symlink: content cannot leak through search_files
  - external dir symlink: contents are not walked
  - broken / absolute-outside symlinks: skipped without crashing
  - read_file still rejects external symlinks (unchanged behavior)
  - in-root file symlinks: still found by search_files and readable
  - normal files and subdirectories: searched as before
  - search_files path argument that escapes the root is rejected
  - _inside_root containment helper unit checks

Run:  python3 tests/test_search_symlinks.py
"""
import importlib.util
import os
import sys
import tempfile
from pathlib import Path

TOOL = str(Path(__file__).resolve().parent.parent / "ansible_review.py")

RESULTS = []

EXTERNAL_TOKEN = "Zz-EXTERNAL-SECRET-7419"
INROOT_TOKEN = "Qq-INROOT-OK-2580"
SUB_TOKEN = "Ss-SUBFILE-1357"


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
    """Review root fixture: normal files plus symlinks in/out of the root."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "site.yml").write_text("hosts: all\nstate: latest\n", encoding="utf-8")
    (root / "sub").mkdir()
    (root / "sub" / "vars.yml").write_text(f"sub_var: {SUB_TOKEN}\n", encoding="utf-8")

    # Sibling directory OUTSIDE the review root with distinctive content.
    outside = root.parent / "outside"
    outside.mkdir(exist_ok=True)
    (outside / "secret.txt").write_text(f"password: {EXTERNAL_TOKEN}\n", encoding="utf-8")
    (outside / "hidden_dir").mkdir(exist_ok=True)
    (outside / "hidden_dir" / "deep.yml").write_text(f"deep: {EXTERNAL_TOKEN}-deep\n",
                                                      encoding="utf-8")

    # In-root target + symlink to it (legitimate, must stay searchable).
    (root / "inside_target.txt").write_text(f"note: {INROOT_TOKEN}\n", encoding="utf-8")
    os.symlink("inside_target.txt", root / "inside_link.txt")

    # Symlinks that escape the root.
    os.symlink(str(outside / "secret.txt"), root / "ext_link.txt")          # abs external file
    os.symlink("../outside/secret.txt", root / "rel_ext_link.txt")           # rel external file
    os.symlink(str(outside), root / "ext_dir")                              # external directory
    os.symlink("/nonexistent-xyz-outside-987", root / "broken_ext.txt")      # broken, outside-ish
    return outside


def main():
    ar = load_tool()
    excluded = ar.make_excluder({})

    with tempfile.TemporaryDirectory(prefix="ar-search-sym-") as tmp:
        base = Path(tmp)
        root = base / "fixture"
        make_fixture(root)

        te = ar.ToolExecutor(root, excluded)

        # ---- unit: _inside_root containment helper --------------------------
        check("_inside_root accepts the root itself",
              ar._inside_root(root.resolve(), root.resolve()))
        check("_inside_root accepts a child path",
              ar._inside_root(root.resolve(), root.resolve() / "site.yml"))
        check("_inside_root rejects an external path",
              not ar._inside_root(root.resolve(), (root.parent / "outside" / "secret.txt").resolve()))
        # Sibling dir sharing a prefix must not count as inside.
        check("_inside_root rejects prefix-twin directories",
              not ar._inside_root(Path(str(root.resolve()) + "-twin"),
                                  Path(str(root.resolve()) + "-twin-x")))

        # ---- the escape: external file symlink must not leak via search -----
        out = te.search_files({"pattern": EXTERNAL_TOKEN[:12], "path": "."})
        check("search_files does not disclose external file content",
              EXTERNAL_TOKEN not in out, out)
        check("search_files does not mention the external path",
              "secret.txt" not in out and "outside" not in out, out)
        out2 = te.search_files({"pattern": "password", "path": "."})
        check("search_files does not disclose external 'password:' line",
              EXTERNAL_TOKEN not in out2, out2)

        # ---- external directory symlink must not be walked ------------------
        out3 = te.search_files({"pattern": EXTERNAL_TOKEN, "path": "."})
        check("external dir symlink contents not searched",
              f"{EXTERNAL_TOKEN}-deep" not in out3, out3)
        err = _capture_error(ar, te.search_files, {"pattern": "deep", "path": "../outside"})
        check("search_files path arg escaping root is rejected",
              "escapes review root" in err, err)
        err2 = _capture_error(ar, te.search_files, {"pattern": "deep", "path": "ext_dir"})
        check("search_files path via external dir symlink is rejected",
              "escapes review root" in err2, err2)

        # ---- broken symlinks are skipped without crashing -------------------
        out5 = te.search_files({"pattern": "xyz", "path": "."})
        check("broken symlink does not crash search_files",
              isinstance(out5, str), out5)

        # ---- in-root behavior remains covered -------------------------------
        out6 = te.search_files({"pattern": "state: latest", "path": "."})
        check("normal file still searchable", "site.yml:2: state: latest" in out6, out6)
        out7 = te.search_files({"pattern": SUB_TOKEN, "path": "."})
        check("subdirectory file still searchable", f"sub/vars.yml:1: sub_var: {SUB_TOKEN}" in out7,
              out7)
        out8 = te.search_files({"pattern": INROOT_TOKEN, "path": "."})
        check("in-root file symlink target still searchable", INROOT_TOKEN in out8, out8)
        check("in-root file symlink shown under its own name",
              "inside_link.txt:1:" in out8, out8)

        # ---- read_file parity (unchanged behavior) --------------------------
        try:
            r = te.read_file({"path": "ext_link.txt"})
            leaked = EXTERNAL_TOKEN in r
        except ar.ReviewError as e:
            leaked = False
            check("read_file rejects external symlink", "escapes review root" in str(e), str(e))
        else:
            check("read_file rejects external symlink", False, f"returned: {r[:80]}")
        check("read_file result never contains external token (when not raised)",
              not leaked)

        r2 = te.read_file({"path": "inside_link.txt"})
        check("read_file still reads in-root symlink", INROOT_TOKEN in r2, r2)

        # ---- search within a subdirectory still respects policy -------------
        out9 = te.search_files({"pattern": "hosts", "path": "."})
        check("search from root '.' unchanged", "site.yml:1: hosts: all" in out9, out9)

    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    if failed:
        for name, _, detail in failed:
            print(f"FAILED: {name}\n  {detail}")
        sys.exit(1)


def _capture_error(ar, fn, args):
    """Call fn(args); return the str of the raised ReviewError, else ''."""
    try:
        fn(args)
    except ar.ReviewError as e:
        return str(e)
    return ""


if __name__ == "__main__":
    main()