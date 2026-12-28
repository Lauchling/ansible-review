#!/usr/bin/env python3
"""
ansible-review — LLM-powered cleanliness review for Ansible playbooks.

Runs non-interactively (no chat): an LLM agent explores the playbook tree with
tools, then submits a structured report. The report is printed to the terminal
and the exit code signals the verdict.

Exit codes:
    0  playbook passed the review
    1  review completed, playbook deemed insufficient
    2  review could not be completed (config/API/agent error)

Terminal output: the report goes to stdout; progress (phases, turns, tool
calls, timing) goes to stderr so stdout stays machine-readable.

With --test the exit code signals the endpoint test instead:
    0  endpoint reachable, auth accepted, model responded
    2  test failed (config / connectivity / auth / model problem)

Usage:
    ansible-review [--config FILE] [--path DIR] [--init] [--json FILE]
                   [--markdown FILE] [--verbose] [--no-color] [--test]
"""

import argparse
import http.client
import json
import math
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

VERSION = "0.1.0"

# Minimum score (0-100) required for a "pass" verdict. Configurable via the
# `pass_score` config key or the --pass-score flag.
DEFAULT_PASS_SCORE = 70

# Bounds on model-supplied regexes (search_files tool).
#
# The pattern the model supplies is compiled and applied to every line of
# every file under the review root (files up to 2 MB). A catastrophic
# backtracking pattern (e.g. (a+)+ against a long run of 'a') can burn CPU
# unboundedly, and the configured LLM request timeout does not cover tool
# execution. Two defenses:
#   1. static pattern limits — a length cap and rejection of nested
#      quantifiers (the classic backtracking shape), with immediate feedback
#      returned to the model;
#   2. a hard wall-clock execution timeout, enforced by running the scan in
#      a child process that is SIGKILLed when it exceeds the bound. Signals
#      cannot interrupt the C regex engine (a hung matcher never checks for
#      them) and a thread cannot be killed, so a separate process is the only
#      reliable guarantee.
DEFAULT_SEARCH_TIMEOUT = 10.0  # seconds; config key: search_timeout
MAX_SEARCH_PATTERN_LEN = 200   # characters

# A quantifier applied to a group whose content itself contains a quantifier:
# the classic catastrophic-backtracking shape ((a+)+, ((a+))+, (a*)*, ...).
_QUANT_BODY_RE = re.compile(r"\{[0-9,]+\}")


def _nested_quantifier_match(pattern):
    """Return the nested-quantifier snippet found in ``pattern``, else None.

    Scans for a quantifier applied to a group whose content itself contains a
    quantifier (directly or through a nested group) — the classic
    catastrophic-backtracking shape. A quantifier *inside* a group is harmless
    on its own (independent quantifiers do not multiply); only a quantifier
    OUTSIDE such a group creates the exponential shape. Heuristic fast-fail;
    the execution timeout remains the hard guarantee against anything that
    slips through.
    """
    stack = []  # open groups as (had_quantifier, open_index)
    in_class = False
    i = 0
    n = len(pattern)
    while i < n:
        c = pattern[i]
        if c == "\\":
            i += 2
            continue
        if in_class:
            if c == "]":
                in_class = False
            i += 1
            continue
        if c == "[":
            in_class = True
            i += 1
            continue
        if c == "(":
            stack.append((False, i))
            i += 1
            continue
        if c == ")":
            if stack:
                had_q, open_at = stack.pop()
                if had_q and stack:
                    stack[-1] = (True, stack[-1][1])  # propagate to parent
                j = i + 1
                if j < n:
                    if pattern[j] in "+*":
                        if had_q:
                            return pattern[open_at:j + 1]
                        i = j + 1
                        continue
                    m = _QUANT_BODY_RE.match(pattern, j)
                    if m:
                        if had_q:
                            return pattern[open_at:m.end()]
                        i = m.end()
                        continue
            i += 1
            continue
        if c in "+*" or c == "{":
            if c == "{":
                m = _QUANT_BODY_RE.match(pattern, i)
                if not m:
                    i += 1
                    continue
                end = m.end()
            else:
                end = i + 1
            if stack:
                stack[-1] = (True, stack[-1][1])
            i = end
            continue
        i += 1
    return None

# --------------------------------------------------------------------------
# Errors
# --------------------------------------------------------------------------

class ReviewError(Exception):
    """Fatal error -> exit code 2."""


def _one_line(text):
    """Collapse a (possibly multi-line) message into one line for concise stderr output."""
    return " ".join(str(text).split())


# --------------------------------------------------------------------------
# Terminal progress logging
# --------------------------------------------------------------------------

class Progress:
    """Structured run logging so a long review is never opaque.

    Everything goes to stderr — stdout is reserved for the report so it stays
    machine-readable. Each line carries an elapsed-time stamp; phases, turns,
    tool calls and their outcomes are all announced. Colors follow the same
    rules as the report (TTY + not --no-color + not NO_COLOR).
    """

    def __init__(self, verbose=False, color=False, stream=None):
        self.verbose = verbose
        self.color = color
        self.stream = stream if stream is not None else sys.stderr
        self.t0 = time.time()

    def _paint(self, text, code):
        if self.color and code:
            return f"\033[{code}m{text}\033[0m"
        return text

    def _stamp(self):
        return self._paint(f"[{time.time() - self.t0:6.1f}s]", "2")

    def emit(self, line, code=None):
        self.stream.write(f"{self._stamp()} {self._paint(line, code)}\n")
        self.stream.flush()

    def banner(self, lines):
        for ln in lines:
            self.emit(ln, "1")

    def phase(self, index, total, name):
        pad = "─" * max(0, 48 - len(name))
        self.emit(f"── Phase {index}/{total} · {name} {pad}", "1;36")

    def note(self, msg):
        self.emit(msg)

    def ok(self, msg):
        self.emit(f"✓ {msg}", "1;32")

    def warn(self, msg):
        self.emit(f"! {msg}", "1;33")

    def fail(self, msg):
        self.emit(f"✗ {msg}", "1;31")

    def turn(self, n, total):
        self.emit(f"Turn {n}/{total} — waiting for model…")


def human_size(n):
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n / (1024 * 1024):.1f} MB"


def human_duration(seconds):
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    return f"{seconds // 60}m {seconds % 60:02d}s"


def describe_args(name, args):
    """Compact one-line rendering of a tool call's arguments."""
    if not isinstance(args, dict) or not args:
        return ""
    parts = []
    for k, v in args.items():
        if isinstance(v, str) and (not v or " " in v or k == "pattern"):
            parts.append(f"{k}={v!r}")
        else:
            parts.append(f"{k}={v}")
    text = " ".join(parts)
    if len(text) > 100:
        text = text[:97] + "..."
    return text


def summarize_result(name, result):
    """One-line summary of a successful tool result for the progress log."""
    lines = result.splitlines()
    if name == "list_dir":
        return f"{len(lines)} entries"
    if name == "read_file":
        return f"{human_size(len(result.encode('utf-8')))} · {len(lines)} lines"
    if name == "search_files":
        if result == "(no matches)":
            return "no matches"
        hits = [l for l in lines if not l.startswith("... (truncated")]
        return f"{len(hits)} matches"
    return f"{len(lines)} lines"


# --------------------------------------------------------------------------
# Config loading (PyYAML if available, tiny fallback parser otherwise)
# --------------------------------------------------------------------------

def _parse_scalar(s):
    s = s.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'":
        return s[1:-1]
    low = s.lower()
    if low in ("true", "yes"):
        return True
    if low in ("false", "no"):
        return False
    if low in ("null", "~", ""):
        return None
    try:
        return int(s)
    except ValueError:
        pass
    try:
        return float(s)
    except ValueError:
        pass
    return s


def _strip_inline_comment(s):
    """Remove an unquoted inline comment from a YAML value string.

    Per the YAML spec, '#' starts a comment only when it is outside quotes and
    either at the start of the value or preceded by whitespace. '#' inside a
    quoted scalar is preserved. A quoted scalar only begins when the first
    non-space character is a quote, so apostrophes in plain scalars
    (e.g. "don't") stay literal.
    """
    out = []
    quote = None
    started = False
    i = 0
    n = len(s)
    while i < n:
        c = s[i]
        if quote is not None:
            out.append(c)
            if c == "\\" and quote == '"' and i + 1 < n:
                out.append(s[i + 1])  # escaped character inside double quotes
                i += 2
                continue
            if c == quote:
                quote = None
            i += 1
            continue
        if c in " \t":
            out.append(c)
            i += 1
            continue
        if not started and c in "\"'":
            quote = c
            started = True
            out.append(c)
            i += 1
            continue
        if c == "#" and (not out or out[-1] in " \t"):
            break  # comment starts here; drop the rest
        out.append(c)
        started = True
        i += 1
    return "".join(out).rstrip()


def _mini_yaml(text):
    """Parse the small YAML subset used by the config file (no PyYAML needed).

    Supports nested mappings, lists, scalars, comments (whole-line and
    unquoted inline). Enough for the config schema this tool defines.
    """
    lines = text.splitlines()

    def skip_blank(i):
        while i < len(lines) and (not lines[i].strip() or lines[i].strip().startswith("#")):
            i += 1
        return i

    def parse(indent, i):
        i = skip_blank(i)
        if i >= len(lines):
            return None, i
        line = lines[i]
        cur = len(line) - len(line.lstrip())
        if cur < indent:
            return None, i
        # list?
        if line.strip().startswith("- "):
            items = []
            while i < len(lines):
                line = lines[i]
                stripped = line.strip()
                if not stripped or stripped.startswith("#"):
                    i += 1
                    continue
                li = len(line) - len(line.lstrip())
                if li < indent or not stripped.startswith("- "):
                    break
                items.append(_parse_scalar(_strip_inline_comment(stripped[2:])))
                i += 1
            return items, i
        # mapping
        result = {}
        while i < len(lines):
            line = lines[i]
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                i += 1
                continue
            li = len(line) - len(line.lstrip())
            if li < indent:
                break
            if li > indent:
                raise ReviewError(f"config: unexpected indentation at line: {line!r}")
            if ":" not in stripped:
                raise ReviewError(f"config: expected 'key: value' at line: {line!r}")
            key, _, val = stripped.partition(":")
            key = key.strip()
            val = _strip_inline_comment(val.strip())
            i += 1
            if val == "":
                j = skip_blank(i)
                if j < len(lines):
                    ni = len(lines[j]) - len(lines[j].lstrip())
                    if ni > indent:
                        sub, i = parse(ni, i)
                        result[key] = sub
                        continue
                result[key] = None
            else:
                result[key] = _parse_scalar(val)
        return result, i

    value, _ = parse(0, 0)
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ReviewError("config: top level must be a mapping")
    return value


def _read_text(path, what):
    """Read a text file, translating I/O and decode failures into ReviewError."""
    try:
        return Path(path).read_text(encoding="utf-8")
    except OSError as e:
        raise ReviewError(f"cannot read {what} {path}: {e}")
    except UnicodeDecodeError as e:
        raise ReviewError(f"{what} {path} is not valid UTF-8: {_one_line(e)}")


def load_config(path):
    text = _read_text(path, "config file")
    try:
        import yaml  # type: ignore
    except ImportError:
        yaml = None
    if yaml is not None:
        try:
            cfg = yaml.safe_load(text)
        except yaml.YAMLError as e:
            raise ReviewError(f"config {path}: invalid YAML — {_one_line(e)}")
    else:
        cfg = _mini_yaml(text)
    if not isinstance(cfg, dict):
        raise ReviewError(f"config {path}: top level must be a mapping")
    return cfg


def bundled_config_path():
    """Path to the config shipped next to this script (the repo's own config), if any."""
    for name in ("ansible-review.yaml", "ansible-review.yml",
                 ".ansible-review.yaml", ".ansible-review.yml"):
        p = Path(__file__).resolve().parent / name
        if p.is_file():
            return p
    return None


def find_config(explicit):
    """Locate the config file. Returns None when no config file exists.

    Explicit --config still hard-fails if the given path is missing; the
    caller decides how to handle a missing *fallback* config (env-only mode).
    """
    if explicit:
        p = Path(explicit)
        if not p.is_file():
            raise ReviewError(f"config file not found: {p}")
        return p
    # 1. Working directory (local config)
    for name in ("ansible-review.yaml", "ansible-review.yml", ".ansible-review.yaml", ".ansible-review.yml"):
        p = Path.cwd() / name
        if p.is_file():
            return p
    # 2. User-level config (global config)
    home_cfg = Path.home() / ".config" / "ansible-review" / "config.yaml"
    if home_cfg.is_file():
        return home_cfg
    # 3. Fallback: config next to the script (the repo's own config)
    script_cfg = bundled_config_path()
    if script_cfg is not None:
        return script_cfg
    return None


# ---------------------------------------------------------------------------
# Environment-variable config overrides
#
# Priority: env > local config (cwd) > global config (user / bundled).
# Every ANSIBLE_REVIEW_<KEY> variable overrides the same key from the config
# file. Blank values are ignored so an empty var never clobbers a file value.
# ---------------------------------------------------------------------------

ENV_PREFIX = "ANSIBLE_REVIEW_"

# env-var suffix -> config key. Numeric values are kept as strings; the
# existing _config_int / _config_float / resolve_pass_score helpers coerce
# them at their point of use, so no extra parsing is needed here.
ENV_CONFIG_KEYS = {
    "MODEL": "model",
    "ENDPOINT": "endpoint",
    "API_KEY": "api_key",
    "API_KEY_ENV": "api_key_env",
    "RULES": "rules",
    "PASS_SCORE": "pass_score",
    "MAX_TURNS": "max_turns",
    "TIMEOUT": "timeout",
    "RETRIES": "retries",
    "TEMPERATURE": "temperature",
    "SEARCH_TIMEOUT": "search_timeout",
}


def env_config_overrides():
    """Config values supplied via ANSIBLE_REVIEW_* environment variables."""
    overrides = {}
    for suffix, key in ENV_CONFIG_KEYS.items():
        val = os.environ.get(ENV_PREFIX + suffix)
        if val:  # non-empty only
            overrides[key] = val
    excl = os.environ.get(ENV_PREFIX + "EXCLUDE")
    if excl and excl.strip():
        overrides["exclude"] = [p.strip() for p in excl.split(",") if p.strip()]
    return overrides


def resolve_api_key(cfg):
    key = cfg.get("api_key")
    if key:
        key = str(key)
    else:
        env = cfg.get("api_key_env")
        if env:
            key = os.environ.get(env)
            if not key:
                raise ReviewError(f"api_key_env '{env}' is not set in the environment")
        else:
            raise ReviewError("config must define 'api_key' or 'api_key_env'")
    # HTTP header values are encoded latin-1 by http.client; a key with
    # characters outside that range would crash the request with an opaque
    # UnicodeEncodeError. Fail fast with an actionable message instead.
    try:
        key.encode("latin-1")
    except UnicodeEncodeError as e:
        raise ReviewError(
            f"api_key contains a character that cannot be encoded in an HTTP "
            f"header ({e.reason}); check the key/secret source"
        )
    return key


def resolve_pass_score(cfg):
    """Minimum score (0-100) required for a 'pass' verdict."""
    raw = cfg.get("pass_score", DEFAULT_PASS_SCORE)
    if raw is None:
        return DEFAULT_PASS_SCORE
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise ReviewError(f"config: 'pass_score' must be an integer 0-100, got {raw!r}")
    if not 0 <= value <= 100:
        raise ReviewError(f"config: 'pass_score' must be between 0 and 100, got {value}")
    return value


def _config_int(cfg, key, default, minimum=None, maximum=None):
    """Read an integer config value; reject bools, non-numeric strings, fractional floats.

    Numeric strings ("2") and integral floats (2.0) are accepted for convenience;
    anything else raises ReviewError so the CLI exits 2 with a clear message
    instead of a traceback.
    """
    raw = cfg.get(key, default)
    if raw is None:
        raw = default
    if isinstance(raw, bool):
        raise ReviewError(f"config: '{key}' must be an integer, got {raw!r}")
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, float):
        if not raw.is_integer():
            raise ReviewError(f"config: '{key}' must be an integer, got {raw!r}")
        value = int(raw)
    elif isinstance(raw, str):
        try:
            value = int(raw.strip())
        except ValueError:
            raise ReviewError(f"config: '{key}' must be an integer, got {raw!r}")
    else:
        raise ReviewError(f"config: '{key}' must be an integer, got {raw!r}")
    if minimum is not None and value < minimum:
        raise ReviewError(f"config: '{key}' must be >= {minimum}, got {value}")
    if maximum is not None and value > maximum:
        raise ReviewError(f"config: '{key}' must be <= {maximum}, got {value}")
    return value


def _config_float(cfg, key, default, minimum=None, maximum=None, positive=False):
    """Read a numeric config value; reject bools, non-numerics, NaN/inf."""
    raw = cfg.get(key, default)
    if raw is None:
        raw = default
    if isinstance(raw, bool):
        raise ReviewError(f"config: '{key}' must be a number, got {raw!r}")
    if isinstance(raw, (int, float)):
        value = float(raw)
    elif isinstance(raw, str):
        try:
            value = float(raw.strip())
        except ValueError:
            raise ReviewError(f"config: '{key}' must be a number, got {raw!r}")
    else:
        raise ReviewError(f"config: '{key}' must be a number, got {raw!r}")
    if not math.isfinite(value):
        raise ReviewError(f"config: '{key}' must be a finite number, got {raw!r}")
    if positive and value <= 0:
        raise ReviewError(f"config: '{key}' must be > 0, got {raw!r}")
    if minimum is not None and value < minimum:
        raise ReviewError(f"config: '{key}' must be >= {minimum}, got {value}")
    if maximum is not None and value > maximum:
        raise ReviewError(f"config: '{key}' must be <= {maximum}, got {value}")
    return value


def validate_config(cfg):
    """Fail fast on invalid numeric config before any I/O or network work.

    Each value is re-checked at its point of use (llm_call, probe_endpoint,
    run_agent), so this exists to surface config errors immediately with a
    clear message rather than a traceback mid-run.
    """
    _config_int(cfg, "max_turns", 30, minimum=0)
    _config_float(cfg, "temperature", 0.2, minimum=0)
    _config_float(cfg, "timeout", 120, positive=True)
    _config_int(cfg, "retries", 2, minimum=0)
    _config_float(cfg, "search_timeout", DEFAULT_SEARCH_TIMEOUT, positive=True)


# --------------------------------------------------------------------------
# Rules
# --------------------------------------------------------------------------

def bundled_rules_path():
    """Path to the rules.md shipped next to this script (the repo's rules)."""
    return Path(__file__).resolve().parent / "rules.md"


_RULE_LINE_RE = re.compile(r"^- ([A-Za-z][A-Za-z0-9_-]*):")


def _split_sections(text):
    """Split a rules document into (header, [(section_title, section_body), ...])."""
    header_lines = []
    sections = []
    title = None
    body = []
    for line in text.splitlines():
        if line.startswith("## "):
            if title is not None:
                sections.append((title, "\n".join(body)))
            title = line[3:].strip()
            body = []
        elif title is None:
            header_lines.append(line)
        else:
            body.append(line)
    if title is not None:
        sections.append((title, "\n".join(body)))
    return "\n".join(header_lines), sections


def _split_rules(body):
    """Split a section body into (preamble, [(rule_id, rule_block), ...]).

    A rule block is a '- ID: ...' line plus its indented continuation lines.
    """
    lines = body.splitlines()
    i = 0
    n = len(lines)
    preamble_lines = []
    while i < n and not _RULE_LINE_RE.match(lines[i]):
        preamble_lines.append(lines[i])
        i += 1
    rules = []
    while i < n:
        m = _RULE_LINE_RE.match(lines[i])
        if not m:
            i += 1
            continue
        block = [lines[i]]
        i += 1
        while i < n:
            line = lines[i]
            if line.strip() == "":
                break
            if line[:1] in (" ", "\t"):
                block.append(line)
                i += 1
            else:
                break
        rules.append((m.group(1), "\n".join(block).rstrip()))
    return "\n".join(preamble_lines).rstrip(), rules


def combine_rules(local_text, repo_text):
    """Merge two rules documents; for duplicate rule ids the local rules win.

    Repo-only content is preserved:
      - Header rules (defined before the first '##' section) are appended to
        the merged header area after the local header rules, unless the local
        document defines the same id anywhere.
      - Sections that exist only in the repo are appended after the local ones.
    A rule id defined anywhere in the local document (header or any section)
    suppresses the repo rule with the same id. Introductory prose follows the
    same precedence: the local header prose wins; the repo's prose is used
    only when the local header has none.
    """
    local_header, local_sections = _split_sections(local_text)
    repo_header, repo_sections = _split_sections(repo_text)

    def section_map(sections):
        d = {}
        for title, body in sections:
            preamble, rules = _split_rules(body)
            d[title] = (preamble, rules)
        return d

    local_map = section_map(local_sections)
    repo_map = section_map(repo_sections)

    # Global set of local rule ids so repo duplicates are suppressed — including
    # rules that appear before the first '##' section, or the whole document
    # when it has no sections at all.
    local_ids = set()
    for _t, (_p, rules) in local_map.items():
        local_ids.update(rid for rid, _ in rules)
    local_prose, local_header_rules = _split_rules(local_header)
    local_ids.update(rid for rid, _ in local_header_rules)

    # Repo header rules that survive: ids not defined anywhere locally, and
    # deduped within the repo header itself (first occurrence wins).
    repo_prose, repo_header_rules = _split_rules(repo_header)
    kept_header_rules = []
    seen_ids = set()
    for rid, blk in repo_header_rules:
        if rid in local_ids or rid in seen_ids:
            continue
        seen_ids.add(rid)
        kept_header_rules.append(blk)

    # Section order: local sections first, then any repo-only sections.
    titles = [t for t, _ in local_sections]
    for t, _ in repo_sections:
        if t not in titles:
            titles.append(t)

    parts = []
    header_blocks = [blk for _rid, blk in local_header_rules] + kept_header_rules
    header_prose = local_prose if local_prose.strip() else repo_prose
    if header_prose.strip():
        parts.append(header_prose.rstrip())
        if header_blocks:
            parts.append("")
    parts.extend(header_blocks)
    for title in titles:
        local_preamble, local_rules = local_map.get(title, ("", []))
        repo_preamble, repo_rules = repo_map.get(title, ("", []))
        merged_rules = list(local_rules)
        for rid, blk in repo_rules:
            if rid not in local_ids:
                merged_rules.append((rid, blk))
        preamble = local_preamble or repo_preamble
        if not merged_rules and not preamble:
            continue
        parts.append("")
        parts.append(f"## {title}")
        if preamble:
            parts.append(preamble)
        for _, blk in merged_rules:
            parts.append(blk)
    return "\n".join(parts).lstrip("\n").rstrip() + "\n"


def load_rules(cfg_path, cfg):
    rules_rel = cfg.get("rules") or "rules.md"
    local_path = None
    p = Path(rules_rel)
    if p.is_file():
        local_path = p
    elif cfg_path is not None:
        # Resolve a rules path that is relative to the config file's directory.
        p2 = Path(cfg_path).parent / rules_rel
        if p2.is_file():
            local_path = p2
    repo_path = bundled_rules_path()
    has_repo = repo_path.is_file()

    if local_path is not None:
        local_text = _read_text(local_path, "rules file")
        # Both present and distinct files -> use both, local wins on duplicate ids.
        if has_repo and local_path.resolve() != repo_path.resolve():
            repo_text = _read_text(repo_path, "rules file")
            return local_path, combine_rules(local_text, repo_text)
        return local_path, local_text
    if has_repo:
        return repo_path, _read_text(repo_path, "rules file")
    raise ReviewError(f"rules file not found: {rules_rel}")


# --------------------------------------------------------------------------
# Filesystem helpers (sandboxed to the review root)
# --------------------------------------------------------------------------

DEFAULT_EXCLUDES = [".git", ".ansible", ".venv", "node_modules", "*.retry", "*.log", "*.swp"]

EXCLUDED_DIR_NAMES = {".git", ".ansible", ".venv", "node_modules", "__pycache__"}


class Excluder:
    """Decides which paths/files are excluded from the review.

    Two entry points, both operating on root-relative paths:

    * ``excluded(rel_parts, name)`` — per-entry check used while walking a
      directory (list_dir / search_files / build_tree). ``rel_parts`` is the
      parent directory's relative path split on "/", ``name`` the entry name.
    * ``path_excluded(rel)`` — whole-path check used before a direct read
      (read_file). Returns True if ANY component of the (already resolved and
      normalized) relative path is excluded, so a file cannot be read through
      a symlink alias, an internal '..' segment, or a path that traverses an
      excluded directory.
    """

    def __init__(self, cfg):
        self.patterns = DEFAULT_EXCLUDES + [str(x) for x in (cfg.get("exclude") or [])]

    @classmethod
    def from_patterns(cls, patterns):
        """Build an Excluder directly from a pattern list.

        Used by the bounded search child process, which receives primitives
        (root, patterns, pattern, rel) rather than a live executor.
        """
        obj = cls.__new__(cls)
        obj.patterns = list(patterns)
        return obj

    def __call__(self, rel_parts, name):
        if name in EXCLUDED_DIR_NAMES:
            return True
        rel = "/".join(list(rel_parts) + [name])
        for pat in self.patterns:
            if fnmatch_rel(rel, pat) or fnmatch_rel(name, pat):
                return True
        return False

    def path_excluded(self, rel):
        """True if any component of the root-relative path ``rel`` is excluded.

        ``rel`` must already be resolved and normalized relative to the review
        root. Each ancestor directory and the final component is tested with the
        same rule list_dir would apply while walking, so the two agree.
        """
        parts = rel.split("/")
        for i, name in enumerate(parts):
            if self(parts[:i], name):
                return True
        return False


def make_excluder(cfg):
    return Excluder(cfg)


def fnmatch_rel(rel, pat):
    from fnmatch import fnmatch
    return fnmatch(rel, pat) or fnmatch(os.path.basename(rel), pat)


def root_rel(root, p):
    """Root-relative posix path of a path inside root ('.' for the root itself).

    Returns None when ``p`` is not under ``root``.
    """
    try:
        return p.relative_to(root).as_posix()
    except ValueError:
        return None


def _inside_root(root_resolved, p):
    """True if resolved path p is root_resolved itself or lies under it.

    Single source of truth for the sandbox containment policy. Both direct
    reads (read_file, via safe_path) and bulk scans (search_files) must use
    this so a symlink can never disclose content from outside the review root.
    """
    return p == root_resolved or str(p).startswith(str(root_resolved) + os.sep)


def safe_path(root, rel):
    """Resolve rel inside root; reject escapes."""
    root = root.resolve()
    if rel in ("", ".", "/"):
        return root
    p = (root / rel).resolve()
    if not _inside_root(root, p):
        raise ReviewError(f"path escapes review root: {rel}")
    return p


def read_text_at(p, rel, max_bytes=24000):
    """Read a file at an already-resolved absolute path (no sandbox check)."""
    if not p.is_file():
        raise ReviewError(f"not a file: {rel}")
    with open(p, "rb") as f:
        head = f.read(max_bytes + 1)
    truncated = len(head) > max_bytes
    data = head[:max_bytes]
    if b"\x00" in data[:4096]:
        return f"[binary file skipped: {rel}]", truncated
    text = data.decode("utf-8", errors="replace")
    if truncated:
        text += f"\n... [truncated at {max_bytes} bytes]"
    return text, truncated


def read_text_sandboxed(root, rel, max_bytes=24000):
    return read_text_at(safe_path(root, rel), rel, max_bytes)


def build_tree(root, excluded, max_entries=400):
    """Directory snapshot for the system prompt.

    Symlink policy: symlinks are never followed. Every link is shown as a
    leaf annotated with its raw target ("name -> target"); a link whose
    target does not exist is annotated "(broken)". Nothing outside the
    review root is listed or stat'ed, and cycles cannot occur because no
    link is ever traversed.
    """
    lines = []
    count = 0

    def kind(e):
        # Directories first, then files, then symlinks. Symlink targets are
        # never stat'ed, so ordering can't leak external metadata either.
        if e.is_symlink():
            return 2
        return 0 if e.is_dir() else 1

    def walk(d, rel_parts, depth):
        nonlocal count
        if depth > 12:
            return
        try:
            entries = sorted(d.iterdir(), key=lambda e: (kind(e), e.name.lower()))
        except OSError:
            return
        for e in entries:
            if excluded(rel_parts, e.name):
                continue
            rel = "/".join(rel_parts + [e.name])
            if e.is_symlink():
                try:
                    target = os.readlink(e)
                except OSError:
                    target = "?"
                broken = "" if os.path.exists(e) else " (broken)"
                lines.append(f"{rel} -> {target}{broken}")
            elif e.is_dir():
                lines.append(f"{rel}/")
                walk(e, rel_parts + [e.name], depth + 1)
            else:
                try:
                    size = e.stat().st_size
                except OSError:
                    size = -1
                lines.append(f"{rel}  ({size} bytes)")
            count += 1
            if count >= max_entries:
                return

    walk(root, [], 0)
    if count >= max_entries:
        lines.append(f"... (tree truncated at {max_entries} entries)")
    return "\n".join(lines) if lines else "(empty directory)"


# --------------------------------------------------------------------------
# LLM client (OpenAI-compatible /chat/completions)
# --------------------------------------------------------------------------

def _as_token_count(value):
    """Tolerant token-count extraction for usage telemetry (bad values count as 0).

    Usage is informational only — a malformed counter must never fail the review.
    """
    if isinstance(value, bool):
        return 0
    if isinstance(value, int) and value > 0:
        return value
    if isinstance(value, float) and value.is_integer() and value > 0:
        return int(value)
    return 0


# Retry/backoff policy for transient endpoint failures (HTTP 429 rate limits
# and 5xx server errors). Shared by llm_call and probe_endpoint so both honor
# the same bounded exponential backoff and Retry-After handling.

RETRY_BACKOFF_BASE = 2.0   # seconds; the first retry waits this long
RETRY_BACKOFF_MAX = 30.0   # seconds; ceiling for the exponential growth


def _retry_after_seconds(headers):
    """Parse a Retry-After header into positive seconds, or None.

    Handles both the delta-seconds form ("120") and the HTTP-date form
    ("Wed, 21 Oct 2026 07:28:00 GMT"). A missing, unparsable, or non-positive
    value yields None so the caller falls back to exponential backoff.
    """
    if headers is None:
        return None
    raw = None
    try:
        raw = headers.get("Retry-After")
    except Exception:
        raw = None
    if raw is None:
        # Header names are case-insensitive; scan as a fallback for odd maps.
        try:
            items = list(headers.items())
        except Exception:
            items = []
        for k, v in items:
            if str(k).lower() == "retry-after":
                raw = v
                break
    if raw is None:
        return None
    raw = str(raw).strip()
    if not raw:
        return None
    try:
        secs = float(raw)
    except ValueError:
        secs = None
    if secs is not None:
        # Negative, zero, NaN or inf values are not a valid wait; ignore them.
        return secs if secs > 0 and math.isfinite(secs) else None
    # HTTP-date form: express the wait as a delay relative to now.
    try:
        import datetime as _dt
        from email.utils import parsedate_to_datetime
        when = parsedate_to_datetime(raw)
        if when is None:
            return None
        now = _dt.datetime.now(when.tzinfo) if when.tzinfo else _dt.datetime.now()
        delta = (when - now).total_seconds()
        return delta if delta > 0 else None
    except Exception:
        return None


def _backoff_delay(attempt, retry_after=None):
    """Seconds to wait before the retry that follows 0-based ``attempt``.

    A positive ``retry_after`` is honored verbatim; otherwise use bounded
    exponential backoff: RETRY_BACKOFF_BASE * 2**attempt, capped at
    RETRY_BACKOFF_MAX.
    """
    if retry_after is not None and retry_after > 0:
        return retry_after
    return min(RETRY_BACKOFF_BASE * (2 ** attempt), RETRY_BACKOFF_MAX)


def llm_call(cfg, messages, tools, progress=None, stats=None):
    endpoint = str(cfg.get("endpoint") or "").rstrip("/")
    if not endpoint:
        raise ReviewError("config: 'endpoint' is required")
    temperature = _config_float(cfg, "temperature", 0.2, minimum=0)
    url = endpoint + "/chat/completions"
    body = {
        "model": cfg.get("model"),
        "messages": messages,
        "temperature": temperature,
    }
    if not body["model"]:
        raise ReviewError("config: 'model' is required")
    if tools:
        body["tools"] = tools
        body["tool_choice"] = "auto"
    data = json.dumps(body).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    api_key = resolve_api_key(cfg)
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    retries = _config_int(cfg, "retries", 2, minimum=0)
    timeout = _config_float(cfg, "timeout", 120, positive=True)
    last_err = None
    for attempt in range(retries + 1):
        try:
            started = time.monotonic()
            req = urllib.request.Request(url, data=data, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            elapsed = time.monotonic() - started
            # Validate the response shape step by step so a malformed payload
            # raises ReviewError (exit 2) instead of a raw TypeError/KeyError.
            if not isinstance(payload, dict):
                raise ReviewError("LLM returned an unexpected response shape")
            choices = payload.get("choices")
            if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
                raise ReviewError("LLM returned an unexpected response shape")
            msg = choices[0].get("message")
            if not isinstance(msg, dict):
                raise ReviewError("LLM returned an unexpected response shape")
            if stats is not None:
                usage = payload.get("usage")
                if not isinstance(usage, dict):
                    usage = {}
                stats["completion_tokens"] += _as_token_count(usage.get("completion_tokens"))
                stats["prompt_tokens"] += _as_token_count(usage.get("prompt_tokens"))
                stats["llm_time"] += elapsed
                stats["calls"] += 1
            return msg
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8", errors="replace")[:400]
            except Exception:
                pass
            last_err = f"HTTP {e.code}: {detail}"
            if e.code == 429 and attempt < retries:
                delay = _backoff_delay(attempt, _retry_after_seconds(e.headers))
                if progress:
                    progress.warn(f"LLM request rate-limited (HTTP 429) — retry {attempt + 1}/{retries} in {delay:g}s")
                time.sleep(delay)
                continue
            if e.code >= 500 and attempt < retries:
                delay = _backoff_delay(attempt)
                if progress:
                    progress.warn(f"LLM request failed ({last_err}) — retry {attempt + 1}/{retries} in {delay:g}s")
                time.sleep(delay)
                continue
            if e.code == 429:
                raise ReviewError(f"LLM request rate-limited — {last_err}")
            raise ReviewError(f"LLM request failed — {last_err}")
        except urllib.error.URLError as e:
            last_err = f"network error: {e.reason}"
            if attempt < retries:
                delay = 2 * (attempt + 1)
                if progress:
                    progress.warn(f"LLM request failed ({last_err}) — retry {attempt + 1}/{retries} in {delay}s")
                time.sleep(delay)
                continue
            raise ReviewError(f"LLM request failed — {last_err}")
        # The server (or an intermediary proxy) closed the connection before
        # the declared Content-Length had been sent — e.g. an upstream
        # generation timeout or a crashed worker. http.client.HTTPException
        # covers IncompleteRead, BadStatusLine and RemoteDisconnected;
        # ConnectionError covers bare socket resets that urllib does not
        # wrap. Both are transient: retry like other network errors.
        except (http.client.HTTPException, ConnectionError) as e:
            last_err = f"connection lost: {type(e).__name__}: {_one_line(e)}"
            if attempt < retries:
                delay = 2 * (attempt + 1)
                if progress:
                    progress.warn(f"LLM request failed ({last_err}) — retry {attempt + 1}/{retries} in {delay}s")
                time.sleep(delay)
                continue
            raise ReviewError(f"LLM request failed — {last_err}")
        except (json.JSONDecodeError, KeyError, IndexError, TypeError) as e:
            raise ReviewError(f"LLM returned an unexpected response: {_one_line(e)}")
        # socket.timeout is not a TimeoutError subclass on Python <= 3.9 (it
        # became an alias in 3.10) and urllib re-raises read timeouts bare,
        # so both names must be caught for the retry/exit-2 path.
        except (TimeoutError, socket.timeout):
            last_err = "timeout"
            if attempt < retries:
                delay = 2
                if progress:
                    progress.warn(f"LLM request failed ({last_err}) — retry {attempt + 1}/{retries} in {delay}s")
                time.sleep(delay)
                continue
            raise ReviewError(f"LLM request failed — {last_err}")
    raise ReviewError(f"LLM request failed after retries — {last_err}")


# --------------------------------------------------------------------------
# Endpoint test (--test)
# --------------------------------------------------------------------------

def _auth_description(cfg):
    """Human-readable description of where the API key comes from."""
    if cfg.get("api_key"):
        return "inline api_key"
    env = cfg.get("api_key_env")
    if env:
        return f"env {env}"
    return "(none configured)"


def probe_endpoint(cfg, api_key):
    """Send a minimal chat-completion probe to the configured endpoint.

    Returns (ok, detail, kind). ``kind`` is None on success, otherwise one of
    'connectivity', 'auth', 'model', 'protocol', 'server'. Transient errors
    (429 rate-limit, 5xx, network, timeout, connection loss) are retried
    like llm_call does.
    """
    endpoint = str(cfg.get("endpoint") or "").rstrip("/")
    model = str(cfg.get("model") or "")
    url = endpoint + "/chat/completions"
    body = {"model": model, "messages": [{"role": "user", "content": "ping"}]}
    data = json.dumps(body).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    timeout = _config_float(cfg, "timeout", 120, positive=True)
    retries = _config_int(cfg, "retries", 2, minimum=0)
    started = time.monotonic()
    last_detail = ""
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, data=data, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                status = getattr(resp, "status", None) or resp.getcode()
            try:
                payload = json.loads(raw)
                reply = payload["choices"][0]["message"].get("content") or ""
            except (json.JSONDecodeError, KeyError, IndexError, AttributeError, TypeError):
                return False, (
                    f"HTTP {status} response was not an OpenAI-compatible "
                    f"chat completion: {raw[:200]!r}"
                ), "protocol"
            elapsed = int((time.monotonic() - started) * 1000)
            reply = " ".join(str(reply).split())
            return True, f"HTTP {status} in {elapsed} ms — model replied: {reply[:80]!r}", None
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8", errors="replace")[:300]
            except Exception:
                pass
            if e.code in (401, 403):
                return False, f"HTTP {e.code} — authentication rejected: {detail}", "auth"
            if e.code == 429:
                if attempt < retries:
                    last_detail = "HTTP 429: rate limited"
                    time.sleep(_backoff_delay(attempt, _retry_after_seconds(e.headers)))
                    continue
                return False, f"HTTP 429 — rate limited: {detail}", "server"
            low = detail.lower()
            if "model" in low and any(
                w in low for w in ("not found", "does not exist", "unknown", "not supported", "invalid")
            ):
                return False, f"HTTP {e.code} — model '{model}' not available: {detail}", "model"
            if e.code == 404:
                return False, (
                    f"HTTP 404 — no such path; is '{endpoint}' the base URL "
                    f"of an OpenAI-compatible API?"
                ), "protocol"
            if e.code >= 500 and attempt < retries:
                last_detail = f"HTTP {e.code}: {detail}"
                time.sleep(_backoff_delay(attempt))
                continue
            return False, f"HTTP {e.code}: {detail}", "server"
        except urllib.error.URLError as e:
            last_detail = f"network error: {e.reason}"
            if attempt < retries:
                time.sleep(2 * (attempt + 1))
                continue
            return False, last_detail, "connectivity"
        # Truncated response / dropped connection: retry like other network
        # errors (see llm_call).
        except (http.client.HTTPException, ConnectionError) as e:
            last_detail = f"connection lost: {type(e).__name__}: {_one_line(e)}"
            if attempt < retries:
                time.sleep(2 * (attempt + 1))
                continue
            return False, last_detail, "connectivity"
        # socket.timeout is not a TimeoutError subclass on Python <= 3.9 (it
        # became an alias in 3.10); catch both so timeouts retry and exit 2.
        except (TimeoutError, socket.timeout):
            last_detail = "timed out"
            if attempt < retries:
                time.sleep(2)
                continue
            return False, last_detail, "connectivity"
    return False, f"endpoint test failed after retries — {last_detail}", "connectivity"


def run_endpoint_test(cfg, verbose=False):
    """Validate the configured LLM endpoint without running a review.

    Checks connectivity, auth, and model reachability with a single minimal
    probe. Returns a result dict: endpoint, model, auth, checks, ok.
    """
    endpoint = str(cfg.get("endpoint") or "").rstrip("/")
    model = str(cfg.get("model") or "")
    if not endpoint:
        raise ReviewError("config: 'endpoint' is required")
    if not model:
        raise ReviewError("config: 'model' is required")

    try:
        api_key = resolve_api_key(cfg)
    except ReviewError as e:
        # Missing credentials is itself a failed check, reported as such.
        return {
            "endpoint": endpoint,
            "model": model,
            "auth": _auth_description(cfg),
            "checks": [("auth", False, str(e))],
            "ok": False,
        }

    ok, detail, kind = probe_endpoint(cfg, api_key)
    if verbose:
        print(f"[ansible-review] probe ok={ok} kind={kind} detail={detail}", file=sys.stderr)

    if ok:
        checks = [
            ("connectivity", True, f"reachable — {detail}"),
            ("auth", True, "credentials accepted"),
            ("model", True, f"'{model}' responded"),
        ]
    elif kind == "connectivity":
        checks = [("connectivity", False, detail)]
    elif kind == "auth":
        checks = [
            ("connectivity", True, f"reachable at {endpoint}"),
            ("auth", False, detail),
        ]
    elif kind == "model":
        checks = [
            ("connectivity", True, f"reachable at {endpoint}"),
            ("auth", True, "credentials accepted"),
            ("model", False, detail),
        ]
    else:  # protocol / server
        checks = [
            ("connectivity", True, f"reachable at {endpoint}"),
            ("protocol" if kind == "protocol" else "endpoint", False, detail),
        ]

    return {
        "endpoint": endpoint,
        "model": model,
        "auth": _auth_description(cfg),
        "checks": checks,
        "ok": ok,
    }


def render_test_report(result, use_color):
    """Render the endpoint test result for the terminal."""
    c = {
        "red": "\033[1;31m", "green": "\033[1;32m",
        "dim": "\033[2m", "bold": "\033[1m", "reset": "\033[0m",
    } if use_color else {k: "" for k in ("red", "green", "dim", "bold", "reset")}

    lines = []
    lines.append(c["bold"] + "LLM endpoint test" + c["reset"])
    lines.append(f"  endpoint: {result['endpoint']}")
    lines.append(f"  model:    {result['model']}")
    lines.append(f"  auth:     {result['auth']}")
    lines.append(c["dim"] + "-" * 64 + c["reset"])
    for label, ok, detail in result["checks"]:
        mark = f"{c['green']}PASS{c['reset']}" if ok else f"{c['red']}FAIL{c['reset']}"
        lines.append(f"  [{mark}] {label.ljust(12)} {detail}")
    lines.append("")
    if result["ok"]:
        lines.append(f"{c['green']}OK{c['reset']} — endpoint reachable, auth accepted, model available.")
    else:
        lines.append(f"{c['red']}FAILED{c['reset']} — endpoint test did not pass; see above.")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Tools exposed to the agent
# --------------------------------------------------------------------------

TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "list_dir",
            "description": "List the entries of a directory inside the review root. Returns names with sizes.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Directory relative to the review root; '.' for the root."}
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a text file inside the review root (truncated at ~24KB).",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "File path relative to the review root."}
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_files",
            "description": "Search file contents with a regex. Returns up to 100 'path:line: match' hits.",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": (
                        f"Regular expression to search for (max {MAX_SEARCH_PATTERN_LEN} "
                        "chars; no nested quantifiers like (a+)+).")},
                    "path": {"type": "string", "description": "Subdirectory to search in; '.' for the whole root."},
                },
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "submit_report",
            "description": "Submit the final review. Call this exactly once when done.",
            "parameters": {
                "type": "object",
                "properties": {
                    "verdict": {"type": "string", "enum": ["pass", "fail"]},
                    "score": {"type": "integer", "description": "Overall cleanliness score, integer 0-100 (required)."},
                    "summary": {"type": "string", "description": "Short overall assessment (2-5 sentences)."},
                    "findings": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "severity": {"type": "string", "enum": ["critical", "warning", "info"]},
                                "rule": {"type": "string", "description": "Rule id from the rules file, e.g. I1."},
                                "file": {"type": "string"},
                                "line": {"type": "integer"},
                                "message": {"type": "string"},
                            },
                            "required": ["severity", "message"],
                        },
                    },
                },
                "required": ["verdict", "score", "summary", "findings"],
            },
        },
    },
]


def _scan_for_matches(root, excluded, rx, rel):
    """Walk the tree under ``root/rel`` and return the search_files result.

    ``root`` must be a resolved Path. This is the body of the bounded search
    child process — it must not assume anything about parent state. Sandbox
    and exclusion policy is identical to read_file: a file is only read when
    its fully-resolved path stays inside the review root and no component of
    the resolved root-relative path is excluded.
    """
    base = safe_path(root, rel)
    hits = []
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = [d for d in dirnames if not excluded(
            os.path.relpath(dirpath, root).split("/"), d)]
        for fn in sorted(filenames):
            if excluded(os.path.relpath(dirpath, root).split("/"), fn):
                continue
            fp = Path(dirpath) / fn
            try:
                resolved = fp.resolve()
            except OSError:
                continue
            if not _inside_root(root, resolved):
                continue
            rel_resolved = root_rel(root, resolved)
            if rel_resolved is not None and excluded.path_excluded(rel_resolved):
                continue
            try:
                if fp.stat().st_size > 2_000_000:
                    continue
                content = fp.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for i, line in enumerate(content.splitlines(), 1):
                if rx.search(line):
                    try:
                        show = fp.relative_to(root)
                    except ValueError:
                        show = fp
                    hits.append(f"{show}:{i}: {line.strip()[:200]}")
                    if len(hits) >= 100:
                        hits.append("... (truncated at 100 matches)")
                        return "\n".join(hits)
    return "\n".join(hits) if hits else "(no matches)"


def _search_child_worker(conn, root, patterns, pattern, rel):
    """Child-process body for a bounded search_files run.

    Sends (status, payload) back over the pipe; every failure mode becomes an
    'error' payload so the parent never blocks forever. The parent SIGKILLs
    this process when the wall-clock bound is exceeded.
    """
    try:
        excluded = Excluder.from_patterns(patterns)
        rx = re.compile(pattern)
        conn.send(("ok", _scan_for_matches(Path(root), excluded, rx, rel)))
    except Exception as e:  # noqa: BLE001 — any failure must still reach the parent
        try:
            conn.send(("error", _one_line(e)))
        except Exception:
            pass
    finally:
        try:
            conn.close()
        except Exception:
            pass


class ToolExecutor:
    def __init__(self, root, excluded, search_timeout=None):
        self.root = Path(root).resolve()
        self.excluded = excluded
        # Hard wall-clock bound (seconds) for one search_files run.
        self.search_timeout = float(
            DEFAULT_SEARCH_TIMEOUT if search_timeout is None else search_timeout)

    def list_dir(self, args):
        rel = str(args.get("path") or ".")
        p = safe_path(self.root, rel)
        if not p.is_dir():
            raise ReviewError(f"not a directory: {rel}")
        # Exclusion is evaluated against the resolved, root-relative path so a
        # symlinked directory cannot be used to bypass the exclude rules.
        rel_resolved = root_rel(self.root, p)
        rel_parts = [] if rel_resolved in (None, ".") else rel_resolved.split("/")
        out = []
        for e in sorted(p.iterdir(), key=lambda e: (e.is_file(), e.name.lower())):
            if self.excluded(rel_parts, e.name):
                continue
            if e.is_dir():
                out.append(f"{e.name}/")
            else:
                try:
                    size = e.stat().st_size
                except OSError:
                    size = -1
                out.append(f"{e.name}  ({size} bytes)")
        return "\n".join(out) if out else "(empty)"

    def read_file(self, args):
        rel = str(args.get("path") or "")
        p = safe_path(self.root, rel)
        # Enforce the exclude rules on the resolved, root-relative path BEFORE
        # reading, so excluded content is never returned. safe_path resolves
        # symlinks and internal '..' segments, so a direct read cannot bypass a
        # directory exclude via a symlink alias or a '..' detour.
        rel_resolved = root_rel(self.root, p)
        if rel_resolved is not None and self.excluded.path_excluded(rel_resolved):
            raise ReviewError(f"path excluded from review: {rel}")
        text, _ = read_text_at(p, rel)
        return text

    def search_files(self, args):
        pattern = str(args.get("pattern") or "")
        rel = str(args.get("path") or ".")
        # Static pattern limits: cheap, immediate feedback for the model
        # before any scan runs. The hard guarantee is the execution timeout
        # enforced in _run_bounded_search below.
        if len(pattern) > MAX_SEARCH_PATTERN_LEN:
            return (f"pattern too long ({len(pattern)} chars, "
                    f"max {MAX_SEARCH_PATTERN_LEN}) — use a shorter, more specific regex")
        nested = _nested_quantifier_match(pattern)
        if nested:
            return (f"rejected pattern: {nested!r} nests a quantifier inside a "
                    "quantified group (catastrophic backtracking risk) — "
                    "rewrite without nested quantifiers")
        try:
            re.compile(pattern)
        except re.error as e:
            return f"invalid regex: {e}"
        # Validate the path in the parent so the documented ReviewError
        # contract is preserved: the child process would otherwise turn the
        # escape rejection into a returned string instead of raising.
        safe_path(self.root, rel)
        return self._run_bounded_search(pattern, rel)

    def _run_bounded_search(self, pattern, rel):
        """Execute the scan in a child process with a hard wall-clock bound.

        The bound is enforced with SIGKILL after ``self.search_timeout``
        seconds: signals cannot interrupt the C regex engine (a hung matcher
        never checks for them) and a thread cannot be killed, so a separate
        process is the only reliable guarantee.
        """
        import multiprocessing
        try:
            ctx = multiprocessing.get_context("fork")
        except ValueError:
            # Non-Unix platform: fall back to the default start method
            # (spawn on Windows). The worker args are primitives, so this
            # works there too.
            ctx = multiprocessing.get_context()
        parent_conn, child_conn = ctx.Pipe()
        proc = ctx.Process(
            target=_search_child_worker,
            args=(child_conn, str(self.root), list(self.excluded.patterns), pattern, rel),
        )
        try:
            proc.start()
        except OSError:
            # Could not start a child at all: degrade to an unbounded
            # in-process run (the static pattern limits still apply) rather
            # than failing the whole search.
            parent_conn.close()
            child_conn.close()
            return _scan_for_matches(self.root, self.excluded, re.compile(pattern), rel)
        child_conn.close()  # the parent keeps only the read end
        deadline = time.monotonic() + self.search_timeout
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    if proc.is_alive():
                        proc.kill()  # SIGKILL — always works, even mid-backtrack
                    proc.join()
                    return (f"search timed out after {self.search_timeout:g}s — "
                            "the pattern is too expensive for the input; simplify it")
                if parent_conn.poll(remaining):
                    try:
                        status, payload = parent_conn.recv()
                    except (EOFError, OSError):
                        return "search failed: the search process ended without a result"
                    if proc.is_alive():
                        proc.join(1)
                    if status == "ok":
                        return payload
                    return f"search failed: {payload}"
                if not proc.is_alive():
                    return "search failed: the search process ended without a result"
        finally:
            parent_conn.close()
            if not proc.is_alive():
                try:
                    proc.close()
                except Exception:
                    pass

    def dispatch(self, name, args):
        if name == "list_dir":
            return self.list_dir(args)
        if name == "read_file":
            return self.read_file(args)
        if name == "search_files":
            return self.search_files(args)
        raise ReviewError(f"unknown tool: {name}")


# --------------------------------------------------------------------------
# Agent loop
# --------------------------------------------------------------------------

SYSTEM_TEMPLATE = """\
You are an expert Ansible code reviewer. Your job: grade the cleanliness of the
Ansible content under the review root, strictly following the rules below.

# Review rules
{rules}

# How to work
- Explore the directory tree with list_dir / read_file / search_files before drawing conclusions.
- Base every finding on concrete evidence: file, line (if known), and the rule id it violates.
- Be strict but fair. Do not invent problems that are not there. Do not pad the report.
- Turn budget: {max_turns} assistant turns. If you run out without submitting, you get one final forced submission attempt — then submit your best assessment, even if it is incomplete.
- When you have enough evidence, call submit_report exactly once with your verdict.
- If you run low on turns, submit your best assessment anyway and note limitations in the summary.

# Output contract
submit_report(verdict: "pass"|"fail", score: 0-100, summary: string,
              findings: [{{severity: "critical"|"warning"|"info", rule: string, file: string, line: int, message: string}}])

verdict is "pass" only if there are no critical findings and at most one warning.
Any critical finding, or many warnings, means "fail".
score is REQUIRED and must be an integer 0-100; a missing or non-integer score
fails the whole review (exit 2), so always provide it.
The harness gates the final verdict on your score: the playbook passes only if
score >= {pass_score} AND there are no critical findings — a critical finding
always forces "fail" no matter how high the score. Calibrate accordingly.
"""


def try_parse_submit_from_text(text):
    """Fallback for models that emit the report as text instead of a tool call."""
    if not text:
        return None
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    candidates = [m.group(1)] if m else []
    candidates.append(text)
    for cand in candidates:
        try:
            obj = json.loads(cand)
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(obj, dict) and "verdict" in obj:
            return obj
    return None


# Reasoning fields seen in OpenAI-compatible chat-completion responses. Values
# are preserved on the assistant message so providers that require them echoed
# back on later turns (DeepSeek reasoner, Kimi, some gateways) keep working,
# and so they show up in --verbose and --dump-messages.
REASONING_FIELDS = ("reasoning_content", "reasoning")

# Cap for one reasoning value in the --verbose log line (full text is in the dump).
REASONING_LOG_MAX = 2000


def extract_reasoning(msg):
    """Return the supported reasoning fields present in an assistant response.

    Only non-empty values are kept; returns {} when the provider sent none, so
    callers can merge the result straight into the assistant message.
    """
    if not isinstance(msg, dict):
        return {}
    return {f: msg[f] for f in REASONING_FIELDS if msg.get(f)}


def reasoning_log_line(field, value, multi=False):
    """Render one reasoning value as a single stderr log line.

    Non-string values are JSON-encoded; newlines are collapsed and overly long
    values are truncated (the full text stays in the dump file).
    """
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    text = " ".join(text.split())  # keep the log line-based
    if len(text) > REASONING_LOG_MAX:
        text = text[:REASONING_LOG_MAX] + f" ... (+{len(text) - REASONING_LOG_MAX} chars)"
    label = f"model reasoning [{field}]" if multi else "model reasoning"
    return f"{label}: {text}"


def run_agent(cfg, root, rules_text, excluded, tree, progress, dump_path=None, stats=None):
    max_turns = _config_int(cfg, "max_turns", 30, minimum=0)
    system = SYSTEM_TEMPLATE.format(rules=rules_text.strip(), max_turns=max_turns,
                                    pass_score=resolve_pass_score(cfg))
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content":
            f"Review the Ansible content under '{root}'.\n\n"
            f"Directory tree:\n{tree}\n\n"
            f"Begin by exploring with the tools, then call submit_report."},
    ]

    def _dump():
        if not dump_path:
            return
        try:
            with open(dump_path, "w", encoding="utf-8") as f:
                json.dump(messages, f, indent=2, ensure_ascii=False)
            progress.ok(f"message dump written: {dump_path}")
        except OSError as e:
            progress.warn(f"could not write message dump: {e}")

    tools = ToolExecutor(root, excluded,
                         search_timeout=_config_float(cfg, "search_timeout",
                                                      DEFAULT_SEARCH_TIMEOUT, positive=True))
    turns = 0
    try:
        while turns < max_turns:
            progress.turn(turns + 1, max_turns)
            msg = llm_call(cfg, messages, TOOL_SCHEMAS, progress, stats=stats)
            assistant = {"role": "assistant", "content": msg.get("content")}
            reasoning = extract_reasoning(msg)
            assistant.update(reasoning)  # keep reasoning in history: some providers
            # require it echoed back on later turns; it also lands in the dump.
            tool_calls = msg.get("tool_calls")
            if tool_calls:
                assistant["tool_calls"] = tool_calls
            messages.append(assistant)
            if progress.verbose:
                multi = len(reasoning) > 1
                for field, value in reasoning.items():
                    progress.emit(reasoning_log_line(field, value, multi=multi))
                if msg.get("content"):
                    progress.emit(f"model: {msg['content']}")

            if not tool_calls:
                text = msg.get("content") or ""
                parsed = try_parse_submit_from_text(text)
                if parsed:
                    progress.ok("model submitted the report as plain text — finalizing")
                    return finalize(parsed, root, cfg)
                progress.warn(f"model replied without a tool call ({len(text)} chars) — nudging it to continue")
                messages.append({"role": "user", "content":
                    "You replied without calling any tool. Continue your review, "
                    "or call submit_report if you are done."})
                turns += 1
                continue

            for tc in tool_calls:
                if not isinstance(tc, dict):
                    raise ReviewError("LLM returned an unexpected response shape (tool call must be an object)")
                fn = tc.get("function")
                if fn is None:
                    fn = {}
                elif not isinstance(fn, dict):
                    raise ReviewError("LLM returned an unexpected response shape (tool call 'function' must be an object)")
                name = fn.get("name") or "?"
                raw_args = fn.get("arguments") or "{}"
                try:
                    args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                except json.JSONDecodeError:
                    progress.fail(f"{name} — tool arguments were not valid JSON")
                    messages.append({"role": "tool", "tool_call_id": tc.get("id", ""),
                                     "content": f"error: tool arguments were not valid JSON: {raw_args[:200]}"})
                    continue
                progress.emit(f"→ {name} {describe_args(name, args)}".rstrip())
                if progress.verbose:
                    progress.emit(f"    raw args: {str(raw_args)[:400]}")

                if name == "submit_report":
                    n_findings = len(args.get("findings") or []) if isinstance(args, dict) else 0
                    progress.ok(f"submit_report received ({n_findings} findings) — finalizing")
                    return finalize(args, root, cfg)
                try:
                    result = tools.dispatch(name, args if isinstance(args, dict) else {})
                except ReviewError as e:
                    progress.fail(f"{name} → {e}")
                    result = f"error: {e}"
                except Exception as e:  # noqa: BLE001 — tool errors must not crash the review
                    progress.fail(f"{name} → {type(e).__name__}: {e}")
                    result = f"error: {e}"
                else:
                    if result.startswith("invalid regex"):
                        progress.warn(f"{name} → {result}")
                    else:
                        progress.ok(f"{name} → {summarize_result(name, result)}")
                    if progress.verbose:
                        progress.emit(f"    result: {result[:200]}".replace("\n", " "))
                messages.append({"role": "tool", "tool_call_id": tc.get("id", ""), "content": result})
            turns += 1

        # Out of turns: one final forced attempt without tools.
        progress.warn(f"turn budget exhausted ({max_turns} turns) — one final forced submission attempt")
        messages.append({"role": "user", "content":
            "You have exhausted your turns. You must call submit_report now with your "
            "best assessment, even if incomplete."})
        msg = llm_call(cfg, messages, TOOL_SCHEMAS, progress, stats=stats)
        assistant = {"role": "assistant", "content": msg.get("content")}
        reasoning = extract_reasoning(msg)
        assistant.update(reasoning)  # keep reasoning in history + dump
        tool_calls = msg.get("tool_calls")
        if tool_calls:
            assistant["tool_calls"] = tool_calls
        messages.append(assistant)  # the dump must include the final assistant message
        if progress.verbose:
            multi = len(reasoning) > 1
            for field, value in reasoning.items():
                progress.emit(reasoning_log_line(field, value, multi=multi))
            if msg.get("content"):
                progress.emit(f"model: {msg['content']}")
        for tc in tool_calls or []:
            if not isinstance(tc, dict):
                raise ReviewError("LLM returned an unexpected response shape (tool call must be an object)")
            fn = tc.get("function")
            if fn is None:
                fn = {}
            elif not isinstance(fn, dict):
                raise ReviewError("LLM returned an unexpected response shape (tool call 'function' must be an object)")
            if fn.get("name") == "submit_report":
                progress.emit("→ submit_report (final, forced)")
                raw = fn.get("arguments") or "{}"
                try:
                    args = json.loads(raw) if isinstance(raw, str) else raw
                except json.JSONDecodeError:
                    continue
                return finalize(args, root, cfg)
        parsed = try_parse_submit_from_text(msg.get("content") or "")
        if parsed:
            progress.ok("model submitted the report as plain text — finalizing")
            return finalize(parsed, root, cfg)
        raise ReviewError("agent did not submit a report within max_turns")
    finally:
        _dump()


# --------------------------------------------------------------------------
# Report finalization & rendering
# --------------------------------------------------------------------------

SEVERITY_ORDER = {"critical": 0, "warning": 1, "info": 2}
SEVERITY_COLORS = {"critical": "\033[1;31m", "warning": "\033[1;33m", "info": "\033[1;36m"}


def finalize(args, root, cfg):
    if not isinstance(args, dict):
        raise ReviewError("submit_report: payload must be an object")
    verdict = str(args.get("verdict") or "").strip().lower()
    if verdict not in ("pass", "fail"):
        raise ReviewError(f"submit_report: verdict must be 'pass' or 'fail', got {args.get('verdict')!r}")
    findings = args.get("findings") or []
    if not isinstance(findings, list):
        raise ReviewError("submit_report: findings must be a list")
    clean = []
    for f in findings:
        if not isinstance(f, dict):
            continue
        sev = str(f.get("severity") or "info").lower()
        if sev not in SEVERITY_ORDER:
            sev = "info"
        clean.append({
            "severity": sev,
            "rule": str(f.get("rule") or ""),
            "file": str(f.get("file") or ""),
            "line": f.get("line") if isinstance(f.get("line"), int) else None,
            "message": str(f.get("message") or ""),
        })
    clean.sort(key=lambda f: (SEVERITY_ORDER[f["severity"]], f["file"], f["line"] or 0))
    # Fail-closed: the score is required and must be an integer in [0, 100].
    # A missing, non-integer, or out-of-range score is a fatal error (exit 2)
    # — we never clamp, never guess, and never fall back to the model's
    # verdict without a score to gate on.
    score = args.get("score")
    if isinstance(score, bool) or not isinstance(score, int):
        raise ReviewError(
            "submit_report: score is required and must be an integer 0-100, "
            f"got {score!r}")
    if not 0 <= score <= 100:
        raise ReviewError(f"submit_report: score must be between 0 and 100, got {score}")
    return {
        "verdict": verdict,
        "score": score,
        "summary": str(args.get("summary") or "").strip(),
        "findings": clean,
        "root": str(root),
        "model": cfg.get("model"),
        "endpoint": cfg.get("endpoint"),
        "reviewed_at": time.strftime("%Y-%m-%d %H:%M:%S %z"),
    }


def apply_pass_score(report, threshold):
    """Recompute the verdict from the score against the passing threshold.

    Fail-closed policy:
      - the score must be an integer in [0, 100] (finalize() rejects anything
        else before we get here; the gate is strict too);
      - a pass requires score >= threshold;
      - any critical finding vetoes a pass, no matter how high the score.

    Returns (report, note). `note` is a human-readable string when the gate
    changed the model's verdict, else None.
    """
    score = report.get("score")
    if isinstance(score, bool) or not isinstance(score, int) or not 0 <= score <= 100:
        raise ReviewError(f"report: score must be an integer 0-100, got {score!r}")
    model_verdict = report.get("verdict")
    has_critical = any(f.get("severity") == "critical"
                       for f in report.get("findings") or [])
    if score < threshold:
        gated = "fail"
        reason = f"score {score}/100 below pass_score {threshold}"
    elif has_critical:
        gated = "fail"
        reason = f"critical finding(s) block a pass despite score {score}/100"
    else:
        gated = "pass"
        reason = f"score {score}/100 meets pass_score {threshold}"
    if gated == model_verdict:
        return report, None
    report = dict(report)
    report["verdict"] = gated
    return report, f"verdict '{model_verdict}' -> '{gated}' ({reason})"


def render_report(report, use_color):
    c = {
        "red": "\033[1;31m", "green": "\033[1;32m", "yellow": "\033[1;33m",
        "cyan": "\033[1;36m", "dim": "\033[2m", "bold": "\033[1m", "reset": "\033[0m",
    } if use_color else {k: "" for k in ("red", "green", "yellow", "cyan", "dim", "bold", "reset")}

    verdict = report["verdict"]
    v_color = c["green"] if verdict == "pass" else c["red"]
    width = 64
    out = []
    out.append(c["dim"] + "=" * width + c["reset"])
    out.append(f"{c['bold']}Ansible Playbook Review{c['reset']}")
    out.append(f"  root:   {report['root']}")
    out.append(f"  model:  {report['model']} @ {report['endpoint']}")
    out.append(f"  time:   {report['reviewed_at']}")
    out.append(c["dim"] + "=" * width + c["reset"])
    out.append("")
    score = f"  (score {report['score']}/100)" if report["score"] is not None else ""
    out.append(f"VERDICT: {v_color}{verdict.upper()}{c['reset']}{score}")
    out.append("")

    findings = report["findings"]
    if findings:
        out.append(f"Findings ({len(findings)}):")
        for f in findings:
            sev = f["severity"]
            col = SEVERITY_COLORS.get(sev, "") if use_color else ""
            loc = f["file"] or "?"
            if f["line"]:
                loc += f":{f['line']}"
            rule = f" [{f['rule']}]" if f["rule"] else ""
            out.append(f"  {col}[{sev}]{c['reset'] if use_color else ''} {loc}{rule} — {f['message']}")
        out.append("")
    else:
        out.append("Findings: none")
        out.append("")

    if report["summary"]:
        out.append("Summary:")
        for line in report["summary"].splitlines():
            out.append(f"  {line}")
        out.append("")
    return "\n".join(out)


def write_json(report, path):
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(report, f, indent=2, ensure_ascii=False)
    except OSError as e:
        raise ReviewError(f"cannot write JSON report to {path}: {e}")


def write_markdown(report, path):
    lines = [
        "# Ansible Playbook Review",
        "",
        f"- **Root:** `{report['root']}`",
        f"- **Model:** `{report['model']}` @ `{report['endpoint']}`",
        f"- **Time:** {report['reviewed_at']}",
        f"- **Verdict:** {'PASS' if report['verdict'] == 'pass' else 'FAIL'}"
        + (f" (score {report['score']}/100)" if report["score"] is not None else ""),
        "",
    ]
    if report["findings"]:
        lines.append("## Findings")
        lines.append("")
        lines.append("| Severity | Rule | Location | Message |")
        lines.append("|---|---|---|---|")
        for f in report["findings"]:
            loc = f["file"] or "?"
            if f["line"]:
                loc += f":{f['line']}"
            lines.append(f"| {f['severity']} | {f['rule'] or '-'} | `{loc}` | {f['message']} |")
        lines.append("")
    if report["summary"]:
        lines.append("## Summary")
        lines.append("")
        lines.append(report["summary"])
        lines.append("")
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
    except OSError as e:
        raise ReviewError(f"cannot write Markdown report to {path}: {e}")


# --------------------------------------------------------------------------
# --init
# --------------------------------------------------------------------------

INIT_CONFIG = """\
# ansible-review configuration
model: gpt-5.2
endpoint: https://api.openai.com/v1
# Provide the key inline, or via an environment variable (recommended):
# api_key: sk-...
api_key_env: OPENAI_API_KEY

rules: rules.md
# Turn budget; on exhaustion, one final forced submission attempt is added
max_turns: 30
temperature: 0.2
timeout: 120
retries: 2

# Minimum score (0-100) required for a "pass" verdict
pass_score: 70

# Optional: extra glob patterns to exclude from the review (relative paths or file names)
# exclude:
#   - "inventory/*secret*"
"""


def do_init(force=False):
    cfg_path = Path("ansible-review.yaml")
    rules_path = Path("rules.md")
    need_rules = not rules_path.exists() or force
    src = None
    if need_rules:
        src = bundled_rules_path()
        if not src.is_file():
            print(f"error: bundled rules.md not found at {src}", file=sys.stderr)
            return 2
    written = []
    try:
        if cfg_path.exists() and not force:
            print(f"skip: {cfg_path} already exists (use --force to overwrite)")
        else:
            cfg_path.write_text(INIT_CONFIG, encoding="utf-8")
            written.append(str(cfg_path))
        if need_rules:
            rules_path.write_text(_read_text(src, "bundled rules file"), encoding="utf-8")
            written.append(str(rules_path))
        else:
            print(f"skip: {rules_path} already exists (use --force to overwrite)")
    except OSError as e:
        print(f"error: cannot write files: {e}", file=sys.stderr)
        return 2
    if written:
        print("wrote: " + ", ".join(written))
        print("Edit the config (model/endpoint/key) and rules.md, then run: ansible-review")
    return 0


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="ansible-review",
        description="LLM-powered cleanliness review for Ansible playbooks. "
                    "Exit code: 0=pass, 1=fail, 2=error.",
    )
    ap.add_argument("--config", help="config file (default: ./ansible-review.yaml)")
    ap.add_argument("--path", default=".", help="ansible root to review (default: cwd)")
    ap.add_argument("--init", action="store_true", help="write a starter config + rules.md and exit")
    ap.add_argument("--force", action="store_true", help="with --init: overwrite existing files")
    ap.add_argument("--json", dest="json_out", help="also write the report as JSON to this file")
    ap.add_argument("--markdown", dest="md_out", help="also write the report as Markdown to this file")
    ap.add_argument("--verbose", action="store_true",
                    help="extra detail on stderr (full tool arguments, result previews, model replies)")
    ap.add_argument("--no-color", action="store_true", help="disable ANSI colors")
    ap.add_argument(
        "--dump-messages", dest="dump_messages", metavar="FILE",
        help="write the full message history (system prompt, directory tree, every "
             "assistant message incl. reasoning, and every tool result) to this JSON "
             "file for debugging; written even if the review errors out",
    )
    ap.add_argument(
        "--test", action="store_true",
        help="test the configured LLM endpoint (connectivity, auth, model) and exit; "
             "0=endpoint OK, 2=test failed",
    )
    ap.add_argument(
        "--pass-score", dest="pass_score", type=int, metavar="0-100",
        help="minimum score required for a 'pass' verdict (overrides the "
             "config's pass_score; default 70)",
    )
    ap.add_argument("--version", action="version", version=f"ansible-review {VERSION}")
    args = ap.parse_args(argv)

    if args.init:
        return do_init(force=args.force)

    use_color = sys.stdout.isatty() and not args.no_color and not os.environ.get("NO_COLOR")
    progress = Progress(verbose=args.verbose, color=use_color)
    try:
        cfg_path = find_config(args.config)
        overrides = env_config_overrides()
        if cfg_path is not None:
            cfg = load_config(cfg_path)
        else:
            if not overrides:
                raise ReviewError(
                    "no config file found (looked for ansible-review.yaml / "
                    ".ansible-review.yaml in cwd, ~/.config/ansible-review/config.yaml, "
                    "and next to the script) and no ANSIBLE_REVIEW_* environment "
                    "variables set. Run 'ansible-review --init' first."
                )
            cfg = {}
        # env > local config > global config: env vars win over the file.
        cfg.update(overrides)
        # Fail fast on invalid numeric config before any I/O or network work.
        validate_config(cfg)

        if args.test:
            if args.verbose:
                print(f"[ansible-review] endpoint test config={cfg_path or '(env)'}",
                      file=sys.stderr)
            result = run_endpoint_test(cfg, args.verbose)
            print(render_test_report(result, use_color))
            return 0 if result["ok"] else 2

        # Resolve the effective passing-score threshold (CLI flag overrides config).
        pass_threshold = resolve_pass_score(cfg)
        if args.pass_score is not None:
            if not 0 <= args.pass_score <= 100:
                raise ReviewError(f"--pass-score must be between 0 and 100, got {args.pass_score}")
            pass_threshold = args.pass_score
        cfg["pass_score"] = pass_threshold  # keep the system prompt in sync

        rules_path, rules_text = load_rules(cfg_path, cfg)
        root = Path(args.path).resolve()
        if not root.is_dir():
            raise ReviewError(f"not a directory: {args.path}")
        excluded = make_excluder(cfg)

        progress.banner([
            f"ansible-review {VERSION} — LLM cleanliness review",
            f"root:   {root}",
            f"config: {cfg_path if cfg_path is not None else '(env)'}",
            f"rules:  {rules_path}",
            f"model:  {cfg.get('model') or '(unset)'} @ {cfg.get('endpoint') or '(unset)'}",
            f"budget: max_turns={cfg.get('max_turns', 30)} "
            f"timeout={cfg.get('timeout', 120)}s retries={cfg.get('retries', 2)}",
            f"pass:   score >= {pass_threshold}",
        ])
        progress.phase(1, 3, "Prepare")
        # Count top-level rule ids only ('- ID: ...'), not indented sub-bullets.
        rule_count = sum(1 for ln in rules_text.splitlines() if _RULE_LINE_RE.match(ln))
        progress.note(f"rules loaded: {rule_count} rules")
        tree = build_tree(root, excluded)
        progress.note(f"directory tree: {len(tree.splitlines())} entries")

        progress.phase(2, 3, "Review playbook")
        stats = {"completion_tokens": 0, "prompt_tokens": 0, "llm_time": 0.0, "calls": 0}
        report = run_agent(cfg, root, rules_text, excluded, tree, progress,
                           dump_path=args.dump_messages, stats=stats)

        # Gate the verdict on the configured passing score.
        report, gate_note = apply_pass_score(report, pass_threshold)
        if gate_note:
            progress.note(gate_note)

        progress.phase(3, 3, "Finalize report")
        print(render_report(report, use_color))

        if args.json_out:
            write_json(report, args.json_out)
            progress.ok(f"json report written: {args.json_out}")
        if args.md_out:
            write_markdown(report, args.md_out)
            progress.ok(f"markdown report written: {args.md_out}")

        counts = {"critical": 0, "warning": 0, "info": 0}
        for f in report["findings"]:
            counts[f["severity"]] += 1
        score = f" score {report['score']}/100" if report["score"] is not None else ""
        throughput = ""
        if stats["llm_time"] > 0 and stats["completion_tokens"] > 0:
            throughput = f" · {stats['completion_tokens'] / stats['llm_time']:.1f} tok/s"
        progress.ok(
            f"done — verdict {report['verdict'].upper()}{score} · "
            f"{len(report['findings'])} findings "
            f"({counts['critical']} critical, {counts['warning']} warnings, {counts['info']} info) · "
            f"elapsed {human_duration(time.time() - progress.t0)}{throughput}"
        )

        return 0 if report["verdict"] == "pass" else 1
    except ReviewError as e:
        progress.fail(f"review failed: {e}")
        return 2
    except KeyboardInterrupt:
        progress.warn(f"interrupted after {human_duration(time.time() - progress.t0)}")
        return 2
    except Exception as e:  # noqa: BLE001 — final boundary: never leak a traceback
        # Anything unforeseen still exits 2 with a concise message, preserving
        # the documented contract (1 = completed failing review).
        progress.fail(f"unexpected error: {type(e).__name__}: {_one_line(e)}")
        if args.verbose:
            import traceback
            traceback.print_exc(file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())