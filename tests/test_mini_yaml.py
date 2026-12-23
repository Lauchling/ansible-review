#!/usr/bin/env python3
"""Tests for the fallback YAML parser's inline-comment handling.

Everything runs through the stdlib-only code path (PyYAML imports blocked),
which is the mode the tool falls back to when PyYAML is not installed.

Covers:
  - the complete README configuration example parses to clean values
    (endpoint / api_key_env / pass_score no longer contain comment text)
  - unquoted inline comments are stripped; '#' inside quoted scalars survives
  - '#' not preceded by whitespace stays part of the value (YAML rule)
  - comment-only lines are skipped (top level, nested mappings, lists)
  - 'key: # comment' yields a null value; empty values stay None
  - list items keep quoted values and drop inline comments
  - the repo's own bundled ansible-review.yaml parses cleanly
  - end-to-end: the real tool runs the README example config with PyYAML
    blocked (shadow module on PYTHONPATH) and fails only on the missing
    API-key env var — never on the parsed config; stdout stays report-only

Run:  python3 tests/test_mini_yaml.py
"""
import importlib.util
import os
import re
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


def readme_example():
    """The first ```yaml block of README.md — the example users copy."""
    text = (REPO_DIR / "README.md").read_text(encoding="utf-8")
    m = re.search(r"```yaml\n(.*?)```", text, re.S)
    if not m:
        raise RuntimeError("no yaml example found in README.md")
    return m.group(1)


def parse_with_yaml_blocked(ar, text):
    """Run load_config with 'import yaml' forced to fail (stdlib-only mode)."""
    sentinel = object()
    saved = sys.modules.get("yaml", sentinel)
    sys.modules["yaml"] = None  # import machinery raises ImportError for None entries
    try:
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False,
                                         encoding="utf-8") as fh:
            fh.write(text)
            cfg_path = fh.name
        try:
            return ar.load_config(cfg_path)
        finally:
            os.unlink(cfg_path)
    finally:
        if saved is sentinel:
            sys.modules.pop("yaml", None)
        else:
            sys.modules["yaml"] = saved


def main():
    ar = load_tool()

    # ---- sanity: the in-process block really blocks PyYAML ------------------
    sys.modules["yaml"] = None
    try:
        try:
            import yaml  # noqa: F401
            blocked_ok = False
        except ImportError:
            blocked_ok = True
    finally:
        sys.modules.pop("yaml", None)
    check("sanity: 'import yaml' raises ImportError when blocked", blocked_ok)

    # ---- unit: _strip_inline_comment ----------------------------------------
    cases = [
        ("no comment", "rules.md", "rules.md"),
        ("spaces before hash", "value   # comment", "value"),
        ("tab before hash", "value\t# comment", "value"),
        ("hash at start (whole value is a comment)", "# just a comment", ""),
        ("hash not preceded by whitespace stays", "abc#def", "abc#def"),
        ("url fragment stays", "https://x/v1#frag # c", "https://x/v1#frag"),
        ("double-quoted with hash inside", '"sk-#123"', '"sk-#123"'),
        ("double-quoted with trailing comment", '"sk-#123"  # real key', '"sk-#123"'),
        ("single-quoted with hash inside", "'sk-#123'", "'sk-#123'"),
        ("single-quoted with trailing comment", "'sk-#123' # key", "'sk-#123'"),
        ("escaped quote does not end the scalar", r'"a\" # b"', r'"a\" # b"'),
        ("apostrophe in plain scalar stays", "don't # comment", "don't"),
        ("empty string", "", ""),
        ("whitespace only", "   ", ""),
    ]
    for name, raw, want in cases:
        got = ar._strip_inline_comment(raw)
        check(f"strip_inline_comment: {name}", got == want,
              f"{raw!r} -> {got!r}, want {want!r}")

    # ---- the complete README example, PyYAML imports blocked -----------------
    example = readme_example()
    cfg = parse_with_yaml_blocked(ar, example)
    check("README example: model", cfg.get("model") == "gpt-5.2", repr(cfg.get("model")))
    check("README example: endpoint clean",
          cfg.get("endpoint") == "https://api.openai.com/v1", repr(cfg.get("endpoint")))
    check("README example: api_key_env clean",
          cfg.get("api_key_env") == "OPENAI_API_KEY", repr(cfg.get("api_key_env")))
    check("README example: rules", cfg.get("rules") == "rules.md", repr(cfg.get("rules")))
    check("README example: max_turns is int 30", cfg.get("max_turns") == 30, repr(cfg.get("max_turns")))
    check("README example: temperature is float 0.2",
          cfg.get("temperature") == 0.2 and isinstance(cfg.get("temperature"), float),
          repr(cfg.get("temperature")))
    check("README example: timeout is int 120", cfg.get("timeout") == 120, repr(cfg.get("timeout")))
    check("README example: retries is int 2", cfg.get("retries") == 2, repr(cfg.get("retries")))
    check("README example: pass_score is int 70",
          cfg.get("pass_score") == 70 and isinstance(cfg.get("pass_score"), int),
          repr(cfg.get("pass_score")))
    check("README example: resolve_pass_score accepts it", ar.resolve_pass_score(cfg) == 70)
    check("README example: commented-out 'exclude' stays out of the config",
          "exclude" not in cfg, repr(sorted(cfg.keys())))

    # ---- quoted '#' values survive the full parser ---------------------------
    cfg_q = ar._mini_yaml(
        'api_key: "sk-#123"   # use the real key\n'
        "endpoint: https://x/v1 # c\n"
    )
    check("parser: quoted '#' value preserved", cfg_q.get("api_key") == "sk-#123",
          repr(cfg_q.get("api_key")))
    check("parser: inline comment after quoted value stripped",
          cfg_q.get("endpoint") == "https://x/v1", repr(cfg_q.get("endpoint")))

    # ---- comment-only lines are skipped everywhere ---------------------------
    cfg_c = ar._mini_yaml(
        "# leading comment\n"
        "model: m  # inline\n"
        "\n"
        "# standalone comment\n"
        "timeout: 5\n"
    )
    check("parser: comment-only lines skipped",
          cfg_c == {"model": "m", "timeout": 5}, repr(cfg_c))

    cfg_n = ar._mini_yaml(
        "llm:\n"
        "  # comment inside mapping\n"
        "  model: m  # inline\n"
        "  timeout: 5\n"
    )
    check("parser: nested mapping comments handled",
          cfg_n == {"llm": {"model": "m", "timeout": 5}}, repr(cfg_n))

    cfg_l = ar._mini_yaml(
        "exclude:\n"
        "  # comment inside list\n"
        '  - "inventory/*secret*"  # quoted item\n'
        "  - other/*  # plain item\n"
    )
    check("parser: list items keep quoted values, drop comments",
          cfg_l == {"exclude": ["inventory/*secret*", "other/*"]}, repr(cfg_l))

    # ---- 'key: # comment' is a null value, not a string ----------------------
    cfg_k = ar._mini_yaml("endpoint: # nothing here\nmodel: m\n")
    check("parser: comment-only value is None",
          cfg_k == {"endpoint": None, "model": "m"}, repr(cfg_k))

    # ---- empty values (the bundled config style) -----------------------------
    cfg_e = ar._mini_yaml("endpoint:\nmodel:\n")
    check("parser: empty values are None",
          cfg_e == {"endpoint": None, "model": None}, repr(cfg_e))

    # ---- the repo's own bundled config parses cleanly -------------------------
    shipped = ar._mini_yaml((REPO_DIR / "ansible-review.yaml").read_text(encoding="utf-8"))
    check("bundled config: endpoint None", shipped.get("endpoint") is None, repr(shipped.get("endpoint")))
    check("bundled config: model None", shipped.get("model") is None, repr(shipped.get("model")))
    check("bundled config: api_key_env", shipped.get("api_key_env") == "OPENAI_API_KEY",
          repr(shipped.get("api_key_env")))
    check("bundled config: pass_score 70", shipped.get("pass_score") == 70,
          repr(shipped.get("pass_score")))

    # ---- end-to-end: real tool, PyYAML blocked via shadow module -------------
    with tempfile.TemporaryDirectory(prefix="ar-myml-") as tmp:
        root = Path(tmp)
        home = root / "home"
        home.mkdir()
        blocker = root / "pyyaml_blocker"
        blocker.mkdir()
        (blocker / "yaml.py").write_text(
            'raise ImportError("PyYAML blocked by test_mini_yaml")\n', encoding="utf-8")
        # README example, but pointing at an env var that is certainly unset:
        # the tool must get all the way to credential resolution (proving the
        # config parsed) and then fail there — before any network call.
        cfg_text = readme_example().replace("OPENAI_API_KEY", "AR_TEST_MISSING_KEY_XYZ")
        (root / "ansible-review.yaml").write_text(cfg_text, encoding="utf-8")
        (root / "rules.md").write_text("# Rules\n\n- I1: No state: latest without a pin.\n",
                                      encoding="utf-8")
        env = dict(os.environ)
        env.pop("OPENAI_API_KEY", None)
        env.pop("AR_TEST_MISSING_KEY_XYZ", None)
        env["HOME"] = str(home)
        env["NO_COLOR"] = "1"
        env["PYTHONPATH"] = str(blocker) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        p = subprocess.run([sys.executable, TOOL], cwd=str(root), env=env,
                           capture_output=True, text=True, timeout=60)
        out = p.stdout + p.stderr
        check("e2e: exit 2 (missing API key env var)", p.returncode == 2,
              f"got {p.returncode}\n{out}")
        check("e2e: config parsed — failure is the missing key, not the config",
              "AR_TEST_MISSING_KEY_XYZ' is not set" in out, out)
        check("e2e: banner shows the clean endpoint",
              "model:  gpt-5.2 @ https://api.openai.com/v1\n" in out, out)
        check("e2e: banner shows the parsed pass_score",
              "pass:   score >= 70" in out, out)
        check("e2e: no comment text leaked anywhere",
              "any OpenAI-compatible" not in out and "minimum score (0-100)" not in out, out)
        check("e2e: stdout stays report-only (empty on error)", p.stdout == "",
              repr(p.stdout))

    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    if failed:
        for name, _, detail in failed:
            print(f"FAILED: {name}\n  {detail}")
        sys.exit(1)


if __name__ == "__main__":
    main()