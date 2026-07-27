---
name: arrange
description: Operate ai-arrange routing and project controls. Use when the user explicitly asks to enable, disable, inspect, delegate, consult another model, route work across providers, or troubleshoot ai-arrange. In hook-managed projects, follow the injected per-turn contract; this skill is guidance, not the enforcement trigger. Do not use it inside an arrange executor subprocess.
---

# Arrange delegation

The host Hook, not Skill discovery, is the authority for mandatory per-turn routing. Never claim that loading this skill proves a turn was routed. The current session model owns every `self`, `delegate-down`, or `consult-up` decision; do not call another model to classify the route.

Project controls are deterministic and persist outside the repository:

```bash
arrange on --cwd <project>
arrange off --cwd <project>
arrange status --cwd <project>
```

Claude Plugin commands expose the same operations as `/ai-arrange:on`, `/ai-arrange:off`, and `/ai-arrange:status`. Both hosts accept standalone `ai-arrange on`, `ai-arrange off`, and `ai-arrange status` turns. A control turn is exempt; enforcement begins with the next user turn after enabling.

Use ai-arrange at the moment a main session considers handing off work. The main session remains the sole owner of user intent and final acceptance; the executor receives an explicit, bounded brief.

## Safety gate

Read `ARRANGE_DEPTH` before doing anything else. If it is `1` or greater, stop: perform the assigned work yourself and do not invoke arrange, a routing subagent, or another delegation path. This prevents recursive fan-out even when this skill is discoverable in a child process.

## Decide whether delegation is valid

Classify context coupling before comparing model capability or cost:

- Low: a five-part brief can stand alone without quoting this session. Delegation is allowed.
- Medium: the brief depends only on decisions or artifacts already written to files. Delegation is allowed after pointing to those files.
- High: success depends on implicit, unwritten conversation context. Keep the task in the main session.

When uncertain, keep the task. A false delegation risks incorrect work and rework; a false keep only spends more main-model capacity.

For a kept task, create the same brief shape and record the decision:

```bash
arrange record --brief <brief.json> --decision self --reason "<specific coupling or risk reason>"
```

## Select an expert

Run `arrange experts`. Select from the returned strengths and cost tier. Use `--registry <path>` only to override the installed default registry. Do not infer provider endpoints, credentials, or current model names from the registry; claude-lanes owns those transport facts.

Use Consult-Up when a cheap main brain needs a bounded expert opinion. Use Delegate-Down when an expert main brain has a low-coupling execution task. Do not delegate merely because another model is available.

## Write the delegation brief

Create JSON with the complete delegation brief contract:

- `version`: always `1` for the current contract.
- `task_id`: a stable identifier for this bounded task.
- `workflow_id`: a stable identifier shared by turns that may use explicit resume.
- `goal`: one observable outcome.
- `file_pointers`: source files the executor must read directly.
- `claimed_files`: the complete writable set; use an empty list for read-only work.
- `constraints`: confirmed decisions, user boundaries, and forbidden actions.
- `excluded_paths`: failed or rejected approaches that must not be retried.
- `acceptance`: prefer executable commands or observable assertions.
- `coupling`: `low` or `medium`; `high` must not be delegated.
- `mutation_allowed`: true only when writes are authorized. Mutating delegation requires a Git worktree.

Give concurrent tasks disjoint `claimed_files`. The CLI serializes overlapping sets, but good decomposition should make ownership obvious.

The write boundary is a post-execution Git evidence check, not an OS sandbox for lane or Claude adapters. A changed Git HEAD/index or any final changed path outside `claimed_files` makes the run fail and remains visible for inspection; arrange does not silently roll back it.

## Execute and accept

Run:

```bash
arrange run \
  --brief <brief.json> \
  --expert <expert-id> \
  --cwd <target-repository>
```

For a Hook-managed turn, execute the exact injected decision command including its one-time `--capability`. If it selected `delegate-down` or `consult-up`, also pass the exact injected `--turn-id` to `arrange run`. Stop remains blocked until that executor attempt is recorded. Provider or executor failure remains visible and counts as an attempt; it must not trigger silent fallback.

Use `--resume` only for a later turn in the same workflow. Arrange resumes the exact saved session ID and refuses missing or mismatched state; never substitute a global `--last` session.

Treat a nonzero exit, malformed result, undeclared write, missing decision log, or open circuit as a visible failure. Do not silently call another model. Inspect the returned transcript and failure evidence, then either fix the brief once or bring the task back to the main session.

The main session runs the brief's acceptance checks. In Consult-Up, validate the observable effect of applying the advice rather than asking the cheaper main brain to grade the expert's reasoning directly.
