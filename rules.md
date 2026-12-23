# Ansible Playbook Review Rules

Grade the Ansible content against the rules below. Every finding must cite a
rule id. Severity: `critical` (must fix), `warning` (should fix), `info` (nit).

Prefer simplicity: use the smallest construct that does the job. Where a rule
below conflicts with cleverness, simplicity wins.

## Simplicity
- SIM1: No unnecessary variables, for example:
  - Variables that get filled with other variables and are never modified.
  - Variables that provide no configurability and are used sparsely.
- SIM2: No `| default` or checks in places where the variable cannot be empty, for example:
  - Variables that are defined in defaults/main or vars/main.
  - Variables that get set earlier in the playbook.
- SIM3: No big series of complicated shell commands or set_facts that end in a
  shell command. Use a script instead.
- SIM4: Keep the control flow clear — task files should not be too small; keep a
  coherent piece of logic together in each file. A separate helper task file is
  acceptable when it is large, contains one complete task, or is not part of the
  main call flow of main.yml (it is called directly from outside the role).

## Structure & Organization
- S1: Roles follow the conventional layout: `roles/<name>/{tasks,handlers,defaults,vars,meta,templates,files}`.
- S2: One playbook per site/service; no monolithic playbook mixing unrelated concerns.
- S3: `meta/main.yml` declares role dependencies and galaxy metadata where applicable.
- S4: Shared logic lives in roles, not copy-pasted across playbooks.

## Naming & Readability
- N1: Every play, task, and role has a human-readable `name`.
- N2: Playbook/role/variable names are lowercase, snake_case or hyphenated, and descriptive.
- N3: Tasks are grouped logically with block/name banners where helpful.

## Idempotency & Correctness
- I1: No `state: latest` (or `state=latest`) without an explicit version pin; prefer `present`.
- I2: No `command`/`shell` where a dedicated module exists (file, copy, template, apt, yum, ...).
- I3: Destructive or state-changing tasks are guarded (`creates`, `removes`, `when`, `changed_when`).
- I4: Handlers are notified where needed and not duplicated; no side effects inside handlers that break idempotency.

## Security & Secrets
- SEC1: No plaintext secrets in playbooks or vars (use ansible-vault or an external secret lookup).
- SEC2: No blanket `ignore_errors: true` / `failed_when: false` masking failures without justification.
- SEC3: Privilege escalation is scoped (`become` at play level), not sprinkled per task.

## Variables & Inventory
- V1: Role defaults live in `defaults/main.yml`, not hardcoded in tasks.
- V2: Inventory uses meaningful hostnames/groups, not raw IPs, unless documented.
- V3: No unused or orphaned variables; no duplicate definitions across group_vars/host_vars/defaults.

## Style
- ST1: Consistent YAML style: 2-space indent, no trailing whitespace, strings quoted when ambiguous.
- ST2: FQCN module names (`ansible.builtin.*`) are preferred over short names.
- ST3: `when:` conditions use variables, not magic constants; no trailing spaces or tabs in YAML.
