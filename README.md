# ansible-review

LLM-powered cleanliness review for Ansible playbooks. Non-interactive: it runs
an agent that explores your playbook tree, grades it against your `rules.md`,
prints a report, and signals the verdict via exit code.

- **Exit `0`** — playbook passed
- **Exit `1`** — review completed, playbook deemed insufficient
- **Exit `2`** — review could not be completed (config / API / agent error)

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
max_turns: 30
temperature: 0.2
timeout: 120
retries: 2
# exclude:
#   - "inventory/*secret*"
```

The endpoint must speak the OpenAI `/chat/completions` protocol (OpenAI,
OpenRouter, vLLM, Ollama, an internal corporate gateway, etc.).

## Rules (`rules.md`)

Plain Markdown. Each rule should have a stable id (e.g. `I1`, `SEC2`) so
findings can cite them. The agent is told to grade strictly against these and
to reference the rule id in every finding.

## CLI

```
ansible-review [--config FILE] [--path DIR] [--init] [--force]
               [--json FILE] [--markdown FILE] [--verbose] [--no-color]
               [--test]
```

- `--config` — config file (default: `./ansible-review.yaml`, then
  `~/.config/ansible-review/config.yaml`)
- `--path` — ansible root to review (default: cwd)
- `--init` / `--force` — write a starter config + rules; `--force` overwrites
- `--json` / `--markdown` — also write a machine-readable report
- `--verbose` — print tool calls to stderr
- `--no-color` — disable ANSI colors (also honors `NO_COLOR`)
- `--test` — test the configured LLM endpoint and exit without running a
  review (see below)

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
and `retries` from the config, so transient 5xx/network errors are retried
like in a real run.

## How it works

The harness gives the model four tools — `list_dir`, `read_file`,
`search_files`, `submit_report` — and a turn budget. The model explores the
tree, then must call `submit_report(verdict, score, summary, findings[])`. The
harness parses that, renders the report, and exits. If the model never submits
within `max_turns`, the run fails with exit `2`.

File reads are sandboxed to the review root (path escapes are rejected) and
truncated at ~24KB.