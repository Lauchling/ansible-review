#!/usr/bin/env python3
"""Tests for combine_rules — merging local and repo rules documents.

Covers (per task t_1507532e):
  - flat local/repo documents (no '##' sections at all)
  - sectioned local/repo documents
  - repo-only header rules (before the first '##') are merged, not dropped
  - duplicate rule ids: local wins, including ids defined in headers
  - duplicate ids within the repo header: first occurrence wins
  - preservation of local/repo introductory prose

Run:  python3 tests/test_rules_merge.py
"""
import importlib.util
import sys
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


def main():
    ar = load_tool()

    # ---- sectioned local + sectioned repo with a repo header rule -----------
    local = (
        "# Local Rules\n"
        "\n"
        "Local intro prose.\n"
        "\n"
        "- L0: local header rule.\n"
        "\n"
        "## Simplicity\n"
        "- SIM1: local override wins.\n"
        "- LOC1: local-only rule.\n"
    )
    repo = (
        "# Repo Rules\n"
        "\n"
        "Repo intro prose.\n"
        "\n"
        "- R0: repo header rule.\n"
        "\n"
        "## Simplicity\n"
        "- SIM1: repo version (should lose).\n"
        "- SIM2: repo-only rule.\n"
        "## Style\n"
        "- ST1: repo style rule.\n"
    )
    merged = ar.combine_rules(local, repo)

    check("sectioned: repo header rule R0 is merged", "R0: repo header rule" in merged)
    check("sectioned: local header rule L0 is kept", "L0: local header rule" in merged)
    check("sectioned: local header rule precedes repo header rule",
          merged.index("L0") < merged.index("R0"))
    check("sectioned: header rules appear before the first '##'",
          merged.index("R0") < merged.index("## Simplicity"))
    check("sectioned: local wins duplicate section id",
          "local override wins" in merged and "repo version (should lose)" not in merged)
    check("sectioned: repo-only section rule is kept", "SIM2" in merged)
    check("sectioned: repo-only section is appended", "ST1" in merged)
    check("sectioned: local section precedes repo-only section",
          merged.index("Simplicity") < merged.index("Style"))
    # Prose: local wins when both documents have header prose.
    check("sectioned: local intro prose preserved", "Local intro prose." in merged)
    check("sectioned: repo intro prose dropped when local has prose",
          "Repo intro prose." not in merged)
    check("sectioned: output ends with a newline", merged.endswith("\n"))

    # ---- flat local + flat repo (no sections anywhere) ----------------------
    flat_local = "# Rules\n\nFlat local intro.\n\n- I1: flat local rule.\n"
    flat_repo = "# Repo\n\nFlat repo intro.\n\n- I1: repo dupe (should lose).\n- I2: repo unique.\n"
    flat_merged = ar.combine_rules(flat_local, flat_repo)
    check("flat: no sections are introduced", "## " not in flat_merged)
    check("flat: local rule kept", "flat local rule" in flat_merged)
    check("flat: repo duplicate id suppressed", "repo dupe" not in flat_merged)
    check("flat: repo-only header rule merged", "I2: repo unique" in flat_merged)
    check("flat: local header rule precedes repo header rule",
          flat_merged.index("I1") < flat_merged.index("I2"))
    check("flat: local intro prose preserved", "Flat local intro." in flat_merged)
    check("flat: repo intro prose dropped when local has prose",
          "Flat repo intro." not in flat_merged)

    # ---- flat local + sectioned repo: repo header rules still merged --------
    sec_repo = "# Repo\n\nRepo intro.\n\n- R0: repo header rule.\n\n## Idempotency\n- I1: repo dupe.\n- I2: repo unique.\n"
    flat2 = "# Rules\n\n- I1: flat local rule.\n"
    m2 = ar.combine_rules(flat2, sec_repo)
    check("flat-local/sectioned-repo: repo header rule merged",
          "R0: repo header rule" in m2)
    check("flat-local/sectioned-repo: local wins duplicate id",
          "flat local rule" in m2 and "repo dupe" not in m2)
    check("flat-local/sectioned-repo: repo-only rule kept", "I2" in m2)
    check("flat-local/sectioned-repo: header rule before first '##'",
          m2.index("R0") < m2.index("## Idempotency"))

    # ---- duplicate ids in headers -------------------------------------------
    # Same id in local header and repo header -> local text wins.
    dup_local = "# L\n\n- X1: local header text.\n\n## A\n- A1: local a.\n"
    dup_repo = "# R\n\n- X1: repo header text (should lose).\n\n## A\n- A1: repo a (should lose).\n- A2: repo a2.\n"
    dup_merged = ar.combine_rules(dup_local, dup_repo)
    check("dup-id: local header text wins over repo header text",
          "local header text" in dup_merged and "repo header text" not in dup_merged)
    check("dup-id: local section rule wins over repo section rule",
          "local a." in dup_merged and "repo a (should lose)" not in dup_merged)
    check("dup-id: repo-only section rule kept", "A2" in dup_merged)
    check("dup-id: suppressed repo header id appears exactly once",
          dup_merged.count("X1") == 1, dup_merged)

    # Id defined in a local section suppresses the same id in the repo header.
    cross_local = "# L\n\n## A\n- X1: local section rule.\n"
    cross_repo = "# R\n\n- X1: repo header rule (should lose).\n- X2: repo header unique.\n"
    cross_merged = ar.combine_rules(cross_local, cross_repo)
    check("dup-id: local section id suppresses repo header rule",
          "repo header rule" not in cross_merged and "X2" in cross_merged)

    # Same id twice inside the repo header -> first occurrence wins.
    twin_repo = "# R\n\n- X1: first repo header rule.\n- X1: second repo header rule.\n"
    twin_merged = ar.combine_rules("# L\n", twin_repo)
    check("dup-id: first occurrence wins for duplicate ids within repo header",
          "first repo header rule" in twin_merged and "second repo header rule" not in twin_merged)

    # ---- introductory prose preservation ------------------------------------
    # Local has no prose -> the repo's header prose is used.
    prose_merged = ar.combine_rules("## A\n- A1: local a.\n",
                                    "# R\n\nRepo-only intro prose.\n\n## A\n- A2: repo a.\n")
    check("prose: repo intro prose used when local header has none",
          "Repo-only intro prose." in prose_merged)
    check("prose: section rules still merged", "A1" in prose_merged and "A2" in prose_merged)

    # Neither document has prose -> output starts with the first rule.
    nop_prose = ar.combine_rules("- A1: local a.\n", "- A2: repo a.\n")
    check("prose: no prose -> output starts with a rule line",
          nop_prose.startswith("- A1:") and "A2" in nop_prose)

    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    if failed:
        for name, _, detail in failed:
            print(f"FAILED: {name}\n  {detail}")
        sys.exit(1)


if __name__ == "__main__":
    main()