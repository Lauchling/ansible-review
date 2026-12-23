#!/usr/bin/env python3
"""Acceptance tests: list_dir normalization before applying exclusions.

Policy under test (task t_0fbabda4): list_dir derives a normalized,
root-relative path (resolved via safe_path) BEFORE consulting the excluder,
instead of splitting the raw user-supplied path on "/". Therefore every
spelling of the same directory — '', '.', './x', 'x/.', 'x/./y', 'a/../x' —
must produce byte-identical output and identical exclusion decisions.

Coordinate with the direct-read exclusion fix: read_file enforces the same
resolved-path rules, so excluded entries stay hidden through any spelling,
while a '..' spelling that escapes the root is still rejected.

Covers:
  - list_dir output is byte-identical across '.', './', nested and safe
    internal '..' spellings of the same directory
  - excluded entries are hidden and normal entries visible in every spelling
  - a symlinked directory alias lists identically to its real target
  - read_file rejects excluded entries via any spelling (direct, './',
    internal '..', symlink alias) and still reads normal entries
  - '..' spellings that escape the root are rejected (not normalized away)

Run:  python3 tests/test_exclude_spellings.py
"""
import importlib.util
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

TOOL = str(Path(__file__).resolve().parent.parent / "ansible_review.py")

RESULTS = []

SECRET_TOKEN = "***"
VAULT_VALUE = "s3cret-value"
NORMAL_LINE = "state: latest"

# Same patterns as the confirmed repro: the bare inventory/*secret* pattern
# must hide inventory/secret.yml and inventory/group_vars/vault_secret.yml
# no matter how the directory was spelled.
EXCLUDE_PATTERNS = ["secrets/*", "inventory/*secret*"]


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
    """Root with excluded dirs/files, normal entries, and symlink aliases."""
    (root / "secrets" / "nested").mkdir(parents=True)
    (root / "inventory" / "group_vars").mkdir(parents=True)
    (root / "site.yml").write_text(f"{NORMAL_LINE}\n", encoding="utf-8")
    (root / "rules.md").write_text("# Rules\n\n- I1: no latest without a pin.\n", encoding="utf-8")
    (root / "secrets" / "token.txt").write_text(f"{SECRET_TOKEN}\n", encoding="utf-8")
    (root / "secrets" / "nested" / "deep.txt").write_text("deep\n", encoding="utf-8")
    (root / "inventory" / "secret.yml").write_text(f"{VAULT_VALUE}\n", encoding="utf-8")
    (root / "inventory" / "hosts").write_text("web1\nweb2\n", encoding="utf-8")
    (root / "inventory" / "group_vars" / "vault_secret.yml").write_text(f"vault: {VAULT_VALUE}\n",
                                                                        encoding="utf-8")
    (root / "inventory" / "group_vars" / "vars.yml").write_text("k: v\n", encoding="utf-8")
    # Symlink aliases into the excluded tree (skipped if the fs lacks symlinks).
    try:
        os.symlink("secrets/token.txt", root / "alias_file.txt")
        os.symlink("secrets", root / "alias_dir")
    except OSError:
        pass


def list_result(te, rel):
    """Call list_dir; return (raised, output). raised=True on ReviewError."""
    try:
        return False, te.list_dir({"path": rel})
    except Exception as e:  # ReviewError
        return True, str(e)


def read_result(te, rel):
    """Call read_file; return (raised, message). raised=True on ReviewError."""
    try:
        return False, te.read_file({"path": rel})
    except Exception as e:  # ReviewError
        return True, str(e)


def equivalence_group(te, label, spellings, expected=None):
    """Every spelling must yield byte-identical output (and the expected one)."""
    outputs = {}
    for s in spellings:
        raised, out = list_result(te, s)
        check(f"list_dir{label}: {s!r} lists without error", not raised, out)
        outputs[s] = out
    uniq = set(outputs.values())
    check(f"list_dir{label}: all spellings identical ({len(spellings)} spellings)",
          len(uniq) == 1, " vs ".join(f"{s!r}={o!r}" for s, o in outputs.items()))
    if expected is not None:
        check(f"list_dir{label}: expected content", all(o == expected for o in uniq),
              f"expected {expected!r}, got {sorted(uniq)!r}")
    return next(iter(uniq)) if len(uniq) == 1 else None


def main():
    ar = load_tool()
    with tempfile.TemporaryDirectory(prefix="ar-spell-") as tmp:
        root = Path(tmp)
        make_fixture(root)
        excluded = ar.make_excluder({"exclude": EXCLUDE_PATTERNS})
        te = ar.ToolExecutor(root, excluded)

        # ---- root spellings -------------------------------------------------
        root_listing = equivalence_group(
            te, " root", ["", ".", "./", "./.", "inventory/../.", "./inventory/../."])
        if root_listing is not None:
            check("list_dir root: dirs and normal files visible",
                  all(x in root_listing for x in ("inventory/", "secrets/", "rules.md", "site.yml")),
                  root_listing)

        # ---- inventory spellings (the confirmed repro) ----------------------
        inv_listing = equivalence_group(
            te, " inventory",
            ["inventory", "./inventory", "inventory/.", "inventory/./",
             "inventory/../inventory", "./inventory/./../inventory",
             "secrets/../inventory", "./secrets/../inventory/."],
        )
        if inv_listing is not None:
            check("list_dir inventory: secret.yml hidden in every spelling",
                  "secret.yml" not in inv_listing, inv_listing)
            check("list_dir inventory: normal entries visible",
                  "hosts" in inv_listing and "group_vars/" in inv_listing, inv_listing)

        # ---- nested directory spellings -------------------------------------
        gv_listing = equivalence_group(
            te, " group_vars",
            ["inventory/group_vars", "./inventory/group_vars", "inventory/group_vars/.",
             "inventory/group_vars/../group_vars", "inventory/../inventory/group_vars/.",
             "secrets/../inventory/group_vars"],
        )
        if gv_listing is not None:
            check("list_dir group_vars: vault_secret.yml hidden", "vault_secret.yml" not in gv_listing,
                  gv_listing)
            check("list_dir group_vars: vars.yml visible", "vars.yml" in gv_listing, gv_listing)

        # ---- fully-excluded directory spellings -----------------------------
        secrets_listing = equivalence_group(
            te, " secrets",
            ["secrets", "./secrets", "secrets/.", "secrets/./", "inventory/../secrets",
             "./secrets/../secrets"],
            expected="(empty)",
        )

        # ---- symlinked directory alias lists like its target ---------------
        if (root / "alias_dir").is_symlink():
            check("list_dir: symlink alias lists identically to real dir",
                  list_result(te, "alias_dir")[1] == secrets_listing,
                  f"alias={list_result(te, 'alias_dir')[1]!r} real={secrets_listing!r}")

        # ---- read_file: excluded entries rejected via ANY spelling ----------
        for spelling in ["inventory/secret.yml", "./inventory/secret.yml",
                         "inventory/./secret.yml", "inventory/../inventory/secret.yml",
                         "secrets/../inventory/secret.yml"]:
            raised, msg = read_result(te, spelling)
            check(f"read_file: excluded entry rejected via {spelling!r}",
                  raised and SECRET_TOKEN not in msg and VAULT_VALUE not in msg, msg)
        for spelling in ["inventory/group_vars/vault_secret.yml",
                         "./inventory/group_vars/vault_secret.yml",
                         "inventory/group_vars/../group_vars/vault_secret.yml"]:
            raised, msg = read_result(te, spelling)
            check(f"read_file: vault entry rejected via {spelling!r}",
                  raised and VAULT_VALUE not in msg, msg)
        for spelling in ["secrets/token.txt", "./secrets/token.txt", "secrets/./token.txt",
                         "inventory/../secrets/token.txt", "secrets/../secrets/token.txt"]:
            raised, msg = read_result(te, spelling)
            check(f"read_file: excluded token rejected via {spelling!r}",
                  raised and SECRET_TOKEN not in msg, msg)
        if (root / "alias_file.txt").is_symlink():
            raised, msg = read_result(te, "alias_file.txt")
            check("read_file: symlink file alias rejected", raised and SECRET_TOKEN not in msg, msg)
        if (root / "alias_dir").is_symlink():
            raised, msg = read_result(te, "alias_dir/token.txt")
            check("read_file: symlink dir alias rejected", raised and SECRET_TOKEN not in msg, msg)

        # ---- read_file: normal entries readable via any spelling ------------
        for spelling in ["inventory/hosts", "./inventory/hosts", "inventory/./hosts",
                         "inventory/../inventory/hosts", "secrets/../inventory/hosts"]:
            raised, msg = read_result(te, spelling)
            check(f"read_file: normal entry readable via {spelling!r}",
                  not raised and "web1" in msg, msg)

        # ---- escaping '..' spellings are rejected, not normalized -----------
        raised, msg = read_result(te, "../secrets/token.txt")
        check("read_file: '..' escaping root rejected", raised and "escapes" in msg, msg)
        raised, msg = list_result(te, "..")
        check("list_dir: '..' escaping root rejected", raised and "escapes" in msg, msg)
        raised, msg = list_result(te, "inventory/../../inventory")
        check("list_dir: '..' escaping root rejected (nested spelling)",
              raised and "escapes" in msg, msg)

    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    if failed:
        for name, _, detail in failed:
            print(f"FAILED: {name}\n  {detail}")
        sys.exit(1)


if __name__ == "__main__":
    main()