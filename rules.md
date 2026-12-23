# Rules

Keep it simple: prefer the smallest construct that does the job. If a rule
below conflicts with cleverness, simplicity wins.

## Variables

- No unnecessary variables, for example:
  - Variables that get filled with other variables and are never modified
  - Variables that provide no configurability and are used sparsely

## Defaults and checks

- No `| default` or checks in places where the variable cannot be empty, for example:
  - Variables that are defined in defaults/main or vars/main
  - Variables that get set earlier in the playbook

## Shell

- No big series of complicated shell commands or set_facts that end in a
  shell command. Use a script instead.