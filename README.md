# ansible-review

LLM-powered cleanliness review for Ansible playbooks. Non-interactive: it runs
an agent that explores your playbook tree, grades it against your `rules.md`,
prints a report, and signals the verdict via exit code.

- **Exit `0`** — playbook passed
- **Exit `1`** — review completed, playbook deemed insufficient
- **Exit `2`** — review could not be completed (config / API / agent error,
  or a missing / non-integer / out-of-range `score` in the submitted report)

## Requirements

Python ≥ 3.9, standard library only. `PyYAML` is used if present, otherwise a
built-in fallback parser handles the config subset. No other dependencies.

## Quick start

```bash
# 1. Bootstrap a config + rules file in the root of your ansible dir
python3 ansible_review.py --init

# 2. Edit ansible-review.yaml (model, endpoint, api key) and rules.md

# 3. Run it
python3 ansible_review.py
```

Make it a command by adding to your `PATH`, or alias it:

```bash
chmod +x ansible_review.py
alias ansible-review='python3 /path/to/ansible_review.py'
```

## Configuration (`ansible-review.yaml`)

```yaml
model: gpt-5.2
endpoint: https://api.openai.com/v1   # any OpenAI-compatible endpoint
api_key_env: OPENAI_API_KEY           # or: api_key: sk-...
rules: rules.md
max_turns: 30                        # turn budget; on exhaustion, one final forced submission attempt is added
temperature: 0.2
timeout: 120
retries: 2                           # retries for transient failures (429/5xx/network/timeout/connection-loss); exponential backoff
search_timeout: 10                  # hard wall-clock bound (seconds) for one search_files run
pass_score: 70                        # minimum score (0-100) for a "pass" verdict
# exclude:
#   - "inventory/*secret*"
```

The endpoint must speak the OpenAI `/chat/completions` protocol (OpenAI,
OpenRouter, vLLM, Ollama, an internal corporate gateway, etc.).

### Environment-variable overrides (env > local config > global config)

Every config key can be supplied — or overridden — through `ANSIBLE_REVIEW_*`
environment variables. Priority is **env > local config (`./ansible-review.yaml`
in the working dir) > global config** (`~/.config/ansible-review/config.yaml`,
then the config shipped next to the script). Blank values are ignored, so an
empty variable never clobbers a value coming from a config file.

| Environment variable            | Config key       | Notes                           |
|---------------------------------|------------------|---------------------------------|
| `ANSIBLE_REVIEW_MODEL`          | `model`          |                                 |
| `ANSIBLE_REVIEW_ENDPOINT`       | `endpoint`       |                                 |
| `ANSIBLE_REVIEW_API_KEY`        | `api_key`        | inline key (not recommended)    |
| `ANSIBLE_REVIEW_API_KEY_ENV`    | `api_key_env`    | name of the env var holding it  |
| `ANSIBLE_REVIEW_RULES`          | `rules`          |                                 |
| `ANSIBLE_REVIEW_PASS_SCORE`     | `pass_score`     |                                 |
| `ANSIBLE_REVIEW_MAX_TURNS`      | `max_turns`      |                                 |
| `ANSIBLE_REVIEW_TIMEOUT`        | `timeout`        |                                 |
| `ANSIBLE_REVIEW_RETRIES`        | `retries`        |                                 |
| `ANSIBLE_REVIEW_TEMPERATURE`    | `temperature`    |                                 |
| `ANSIBLE_REVIEW_SEARCH_TIMEOUT` | `search_timeout` |                                 |
| `ANSIBLE_REVIEW_EXCLUDE`        | `exclude`        | comma-separated glob list       |

This is what makes config-file-free CI possible — see the GitLab CI section.

## Verdict & passing score

The model returns a `verdict` and a **required** integer `score` in `0-100`.
A missing, non-integer, or out-of-range score is a hard error — the run fails
with exit `2` (the harness never clamps a score or falls back to the model's
own verdict). The final verdict is gated on the score, not on the model's pick:

- the playbook **passes only if `score >= pass_score`** (default `70`);
- a report containing **any critical finding can never pass**, no matter how
  high the score.

So a model that says "pass" but scores below the threshold still exits `1`,
and a high score cannot rescue a report with a critical finding. Override the
threshold per-run with `--pass-score`.

## Rules (`rules.md`)

Plain Markdown. Each rule should have a stable id (e.g. `I1`, `SEC2`) so
findings can cite them. The agent is told to grade strictly against these and
to reference the rule id in every finding.

## Config & rules fallback

The tool never fails just because a file is missing from the working directory —
it falls back to the copies shipped next to the script:

- **Config** — looked up in this order:
  1. `ansible-review.yaml` / `.ansible-review.yaml` in the working dir
  2. `~/.config/ansible-review/config.yaml`
  3. the config shipped next to the script (a placeholder — edit it, or run
     `--init` for a project-local copy)
- **Rules** — if there is no `rules.md` in the working dir, the repo's
  `rules.md` (next to the script) is used. If **both** exist, they are merged:
  your local rules come first and win on duplicate rule ids; repo-only rules
  — including rules defined in the header, before the first `##` section —
  and repo-only sections are appended.

So a bare `python3 ansible_review.py` in any folder reviews against the repo's
rules unless you provide your own.

## CLI

```
ansible-review [--config FILE] [--path DIR] [--init] [--force]
               [--json FILE] [--markdown FILE] [--verbose] [--no-color]
               [--dump-messages FILE] [--test] [--pass-score 0-100]
```

- `--config` — config file. Default lookup order: `ansible-review.yaml` /
  `.ansible-review.yaml` in the working dir, then
  `~/.config/ansible-review/config.yaml`, then the config shipped next to the
  script (see [Config & rules fallback](#config--rules-fallback))
- `--path` — ansible root to review (default: cwd)
- `--init` / `--force` — write a starter config and copy the repo's `rules.md`
  into the current directory; `--force` overwrites
- `--json` / `--markdown` — also write a machine-readable report
- `--verbose` — extra detail on stderr (full tool arguments, result previews,
  and the model's reasoning text each turn)
- `--no-color` — disable ANSI colors (also honors `NO_COLOR`)
- `--dump-messages FILE` — write the full message history (system prompt, directory
  tree, every assistant message incl. reasoning, every tool result) to a JSON file
  for debugging; written even if the review errors out
- `--test` — test the configured LLM endpoint and exit without running a
  review (see below)
- `--pass-score 0-100` — minimum score required for a `pass` verdict; overrides
  the config's `pass_score` for this run (default `70`)

## Testing the endpoint (`--test`)

Validates the config against the live endpoint before committing to a full
run — useful in CI or before a real review:

```bash
ansible-review --test
```

It sends a single minimal `/chat/completions` probe and reports three checks:
**connectivity** (endpoint reachable), **auth** (credentials accepted), and
**model** (the configured model responds). Exit code `0` when all checks
pass, `2` on any failure (bad config, unreachable endpoint, rejected key,
unknown model, non-OpenAI-compatible response). The probe honors `timeout`
and `retries` from the config, so transient failures — HTTP 429 rate limits,
5xx, network errors, timeouts, and connection loss — are retried like in a
real run. A 429 is retried with bounded exponential backoff (2s, 4s, 8s, …
capped at 30s) and a `Retry-After` header, when present, is honored verbatim.

## Debugging the model (reasoning + message dump)

Two ways to see what the model is actually doing:

- `--verbose` prints the model's reasoning text each turn to stderr (in addition
  to tool arguments and result previews), so you can follow its thinking live.
- `--dump-messages FILE` writes the entire message history to a JSON file —
  system prompt, directory tree, every assistant message (including reasoning),
  and every tool result. Useful for offline inspection; it is written even if
  the review errors out.

Supported reasoning fields (`reasoning_content`, `reasoning`) are kept on the
assistant message: they are echoed back to the provider on later turns (some
reasoning models require this) and never mixed into the stdout report. In
`--verbose` each field is printed as `model reasoning: …` (newlines collapsed,
long values truncated; the dump holds the full text).

```bash
# follow the reasoning live
ansible-review --verbose

# dump the full conversation for offline inspection
ansible-review --dump-messages messages.json
```

## Terminal output

The report goes to **stdout** and nothing else does — scripts can consume it
directly. Everything else goes to **stderr** as a timestamped progress log, so
a long review is never opaque:

```
[  0.0s] ansible-review 0.1.0 — LLM cleanliness review
[  0.0s] root:   /srv/ansible
[  0.0s] config: ansible-review.yaml
[  0.0s] rules:  rules.md
[  0.0s] model:  gpt-5.2 @ https://api.openai.com/v1
[  0.0s] budget: max_turns=30 timeout=120s retries=2
[  0.0s] ── Phase 1/3 · Prepare ────────────────────────
[  0.1s] rules loaded: 16 rules
[  0.1s] directory tree: 42 entries
[  0.1s] ── Phase 2/3 · Review playbook ─────────────────
[  0.1s] Turn 1/30 — waiting for model…
[  2.3s] → list_dir path=.
[  2.4s] ✓ list_dir → 14 entries
[  2.4s] Turn 2/30 — waiting for model…
[  5.1s] → read_file path='roles/web/tasks/main.yml'
[  5.2s] ✓ read_file → 3.1 KB · 112 lines
[  5.2s] Turn 3/30 — waiting for model…
[ 41.8s] → submit_report verdict=fail findings=5
[ 41.8s] ✓ submit_report received (5 findings) — finalizing
[ 41.8s] ── Phase 3/3 · Finalize report ────────────────
[ 41.9s] ✓ done — verdict FAIL score 55/100 · 5 findings (1 critical, 3 warnings, 1 info) · elapsed 42s · 23.5 tok/s
```

Each line is stamped with the elapsed time. Phases, the turn counter, every
tool call (with its arguments and outcome), retry backoffs, and the final
verdict summary are all announced. Tool failures (`✗`) and anomalies (`!`)
are highlighted; `--verbose` adds the raw arguments and result previews. The
final line reports the model's generation throughput (tok/s) when the endpoint
returns token usage.

## How it works

The harness gives the model four tools — `list_dir`, `read_file`,
`search_files`, `submit_report` — and a turn budget of `max_turns` assistant
turns. The model explores the tree, then must call
`submit_report(verdict, score, summary, findings[])` with a **required**
integer `score` in `0-100`. The harness parses that, renders the report, and
exits. If the model never submits within `max_turns`, the harness makes **one
final forced submission attempt** — a single extra LLM call beyond `max_turns`,
so at most `max_turns + 1` calls in total. If that attempt also fails to
produce a valid report, or a submitted score is missing / non-integer /
out-of-range, the run fails with exit `2`.

File reads are sandboxed to the review root (path escapes are rejected) and
truncated at ~24KB. The directory tree embedded in the prompt never follows
symlinks: each link is listed with its raw target (`name -> target`, marked
`(broken)` when unresolvable), so nothing outside the review root can leak
into the tree, and symlink cycles cannot hang the walk.

The `exclude` patterns from the config are enforced on every read: files under
an excluded path are never returned by `read_file`, `list_dir`, or
`search_files`. Exclusions are evaluated against the fully resolved,
root-relative path, so a symlink alias or an internal `..` segment cannot be
used to read around them.

`search_files` bounds the model-supplied regex, because the LLM request
timeout does not cover tool execution and a catastrophic-backtracking pattern
can burn CPU unboundedly: patterns are capped at 200 characters, nested
quantifiers like `(a+)+` are rejected with feedback the model can act on, and
every scan runs in a child process that is killed after `search_timeout`
seconds (default 10). Invalid patterns are reported back to the model instead
of failing the run.

## GitLab CI

A ready-to-adapt pipeline lives in [`examples/gitlab-ci.yaml`](examples/gitlab-ci.yaml).
Copy it into the target Ansible repository as `.gitlab-ci.yml` (or point the
`CI_CONFIG_PATH` variable at it). The single `review` job:

- checks out this tool from `ANSIBLE_REVIEW_REPO`,
- fetches `rules.md` from a dedicated rules repository (`RULES_REPO_URL`),
- reads the LLM API key from CyberArk Conjur (`conjur get …`) and configures the
  tool **entirely through `ANSIBLE_REVIEW_*` environment variables** — no config
  file is written and the secret is never written to disk,
- runs the review against the repository's playbooks and uploads the JSON +
  Markdown reports as job artifacts.

The job's exit code is the verdict: `0` = pass, `1` = fail, `2` = error.
Override the rules repo, model, endpoint, and passing score via CI/CD variables.

## Tests

- `python3 tests/test_logging.py` drives the real tool against a scripted mock
  of the model endpoint (stdlib only) and asserts exit codes, stdout purity, and
  the stderr progress log across happy, failure, retry, and sandbox-escape
  scenarios.
- `python3 tests/test_fallback.py` covers the config/rules fallback lookup and
  the local+repo rules merge.
- `python3 tests/test_pass_score.py` covers the fail-closed passing-score gate:
  score validation (missing / non-integer / out-of-range → exit `2`), the
  critical-finding veto, threshold boundaries, the config value, the
  `--pass-score` override, and exit codes.
- `python3 tests/test_reasoning.py` covers reasoning-field preservation:
  `reasoning_content`/`reasoning` on tool-call and final messages, echo-back
  round-trips, dump contents, verbose rendering, and providers that return
  no reasoning fields.
- `python3 tests/test_tree_symlinks.py` covers the prompt tree's symlink
  policy: external directory symlinks, in-root symlinks, cycles, broken
  links, and that no external metadata enters the prompt.
- `python3 tests/test_mini_yaml.py` covers the stdlib-only fallback YAML
  parser: the complete README configuration example parses to clean values
  with PyYAML imports blocked, inline comments are stripped, `#` inside
  quoted scalars survives, and comment-only lines are skipped.
- `python3 tests/test_excludes.py` covers exclude-rule enforcement on reads:
  direct excluded reads, nested paths, internal `..` segments, and file and
  directory symlink aliases — excluded content is never returned.
- `python3 tests/test_search_timeout.py` covers the bounded execution of
  model-supplied regexes: the length cap, nested-quantifier rejection (with
  safe patterns left alone), invalid-regex feedback, the execution-timeout
  bound, and — with the hang fixtures isolated in their own process group —
  that a catastrophic-backtracking pattern terminates instead of hanging the
  harness.
- `python3 tests/test_turn_budget.py` pins the turn-budget accounting: exact
  LLM call counts for max_turns 0, 1, and N (exploration turns plus one final
  forced submission attempt), the matching prompt and README wording, and
  deterministic exhaustion behavior.

No live API or network access needed.