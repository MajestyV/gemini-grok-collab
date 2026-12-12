---
name: gemini-grok-collab
description: >-
  Orchestrates cross-platform multi-agent collaborative research and engineering
  between Antigravity (Gemini) and Cursor/Grok CLI (default: grok-4.7; research
  effort=high, exec effort=medium). Use when the user asks to collaborate with
  Grok/Cursor CLI, delegate implementation to Grok under Gemini's planning and
  review (Plan -> Grok Execute -> Gemini Review), run reverse adversarial code
  review on Gemini's diff, or run bounded multi-agent technical route debates
  with Gemini synthesizing agreements, disagreements, and the optimal route.
---

# Gemini + Grok Multi-Agent Collaboration (`gemini-grok-collab` v2)

Coordinate **Antigravity (Gemini)** and **Cursor/Grok CLI (`grok-4.7`)** through a zero-dependency, cross-platform Python 3.10+ bridge script:

- **Gemini (Antigravity)**: Planner, task decomposer, critical reviewer, verifier, fallback implementer, and final synthesizer.
- **Grok (Cursor/Grok CLI)**: Independent technical counterpart (read-only research/debate & reverse diff review) and autonomous implementation executor (bounded coding/editing).

All Grok invocations MUST go through:
- Bridge CLI: [grok_bridge.py](./scripts/grok_bridge.py)
- Prompt & report templates: [prompt-templates.md](./references/prompt-templates.md)

---

## Cross-Platform Runtime, Auth & Capability Boundaries

Supported hosts (stdlib-only Python 3.10+): **Native Windows**, **Native macOS**, **Native Linux (Ubuntu)**, and **WSL2 Ubuntu** (invoking either native Linux `grok` or Windows `grok.exe`).

1. **Decoupled Defaults**:
   - **Research (`propose` / `debate` / `review`)**: `grok-4.7`, `--effort high` (`GROK_COLLAB_EFFORT`), `--max-turns 10` (`8` for `review`), `--timeout 600` (`360` for `review`), `--stall-timeout 240`.
   - **Execution (`exec`)**: `grok-4.7`, `--effort medium` (`GROK_COLLAB_EXEC_EFFORT`; override `--effort high` for hard algorithms), `--max-turns 12`, `--timeout 600`, `--stall-timeout 240`, **web search disabled by default** (opt in via `--allow-web`), `--no-plan --no-subagents` enabled by default.
2. **Credentials**: Loaded automatically from `CURSOR_API_KEY`, `~/.grok/cursor_api_key.env` (`0600`), `XAI_API_KEY`, or `~/.grok/auth.json`. Under WSL2 invoking Windows `grok.exe`, `grok_bridge.py` automatically forwards keys via `WSLENV` and checks Windows `.grok/auth.json`. Never echo or paste keys into commands, prompts, or reports.
3. **OS & Sandbox Handling**:
   - **Windows**: invoke `python`; `grok_bridge.py` forces UTF-8 I/O, closes `stdin` (`DEVNULL`), streams NDJSON via daemon threads (no POSIX `select()`), and terminates process trees via `taskkill /F /T`.
   - **macOS & Native Linux**: invoke `python3`; uses `start_new_session=True` + process-group `SIGTERM`/`SIGKILL` on timeout/stall; auto-checks `/opt/homebrew/bin/grok` on macOS.
   - **WSL2 → Windows `grok.exe`**: auto-detects `/mnt/c/Users/*/.grok/bin/grok.exe` if no Linux `grok` is installed; translates `--cwd`/`--add-dir`/`--prompt-file`/`--debug-file` via `wslpath -w`; normalizes returned UNC `\\wsl.localhost\...` back to Linux POSIX for `git status` and `--accept-cmd`; scans changed files for CRLF (`crlf_files`). **Never ask Windows `grok.exe` to create Linux POSIX symlinks** — Gemini creates symlinks in WSL, and prefer `--no-shell` when Grok only needs to edit/write files.
   - Local checks (`check`, `status`, reading files, running workspace tests) run inside the standard sandbox (`BypassSandbox: false`). Networked or external-binary Grok calls (`check --live`, `propose`, `debate`, `exec`, `review`) run with `BypassSandbox: true` when sandbox blocks network, `~/.grok`, or `/mnt/c`.
4. **Verified Tool Guards & Streaming Trace**:
   - `propose` / `debate` / `review` run read-only under `--permission-mode dontAsk --no-plan --no-subagents` with verified allowlist `--tools Read,Glob,Grep` (or `Read,Glob,Grep,WebSearch` when web search is enabled) plus `--deny` for `Shell(*)` / `Bash(*)` — zero `"names no tool"` warnings and zero accidental `wsl`/shell aborts.
   - Every invocation streams `--output-format stream-json` into `<state>.trace.jsonl` (and `--debug-file <state>.grok-debug.log` when `--state` is set), captures `session_id` on line 0 (`system:init`), and persists **every attempt** (including failures, `max_turn_requests`, stalls `125`, and timeouts `124`) into State Schema v2.
5. **Workspace Hygiene & Multi-Repo Inspection**:
   - Store briefs, outputs, `state.json`, `.trace.jsonl`, and `.grok-debug.log` under `<appDataDir>/brain/<conversation-id>/scratch/collab-<slug>/`, never as untracked clutter inside the user's git repo.
   - For multi-repo research/absorption, pass repeatable `--add-dir /path/to/other/repo` (persisted in `state.json` and replayed automatically on `debate` and `exec --resume`).
   - Invoke `python3` (Linux/macOS/WSL) or `python` (Windows) directly on `grok_bridge.py <subcmd> ...` without shell chains or `$(...)`.

---

## Mode Selection

| Mode | When to Use | Flow |
| :--- | :--- | :--- |
| **Mode A: Plan → Execute → Review** | Clear coding, scripting, refactoring, or bounded file generation | Gemini plans & splits (≤ 5–8 files/batch) → Grok implements (`exec`) → Gemini independently inspects diff & runs tests (max 2 revision rounds) |
| **Mode B: Bounded Research Debate → Synthesis** | Complex research, architecture design, algorithm selection, trade-offs | Blind independent Round 0 proposals → Independent fact-check + bounded cross-critique (max 2 rounds, hard cap 3) → Gemini dual-delivery synthesis |
| **Mode C: Research → Implementation (Hybrid)** | Complex tasks needing both route exploration and code delivery | Run **Mode B** → align route with user if major choices exist → Run **Mode A** (optionally with `exec --from-research` to fork Mode B's warm cache) |
| **Reverse Review (`review`)** | When Gemini implements directly (e.g. after Mode A circuit breaker or tightly coupled modules) | Gemini implements & tests → Grok audits diff read-only (`review --git-diff` / `--diff-file`) → Gemini resolves valid findings |

---

## Mode A: Plan → Grok Execute → Gemini Review

### Step A1 — Gemini Planning & Batch Budgeting
1. Inspect target files directly as Gemini.
2. Keep each Mode A batch compact (**≤ 5–8 files** or focused edits) and **embed critical interfaces, style snippets, and exact target paths** inside `<scratch>/task_<n>.md` so Grok starts writing by turn 2–4 instead of burning turns re-reading the repo.
3. Explicitly specify: what to change, what NOT to touch, acceptance commands, and (under WSL2 → `grok.exe`) no POSIX symlinks and Unix LF (`\n`). See [prompt-templates.md](./references/prompt-templates.md#template-4-grok-execution-assignment-mode-a).

### Step A2 — Delegate Execution to Grok
```bash
python3 ~/.gemini/config/skills/gemini-grok-collab/scripts/grok_bridge.py exec \
  --cwd /path/to/workspace \
  --state /path/to/scratch/state.json \
  --topic "short-task-name" \
  --prompt-file /path/to/scratch/task_1.md \
  --out /path/to/scratch/exec_1.md
```

Useful flags:
- `--no-shell`: strips `Shell`/`Execute` so Grok edits files cleanly while Gemini (or `--accept-cmd`) runs local tests — recommended under WSL2 → `grok.exe`.
- `--accept-cmd "<cmd>"` (repeatable): bridge runs verification commands locally in normalized `local_cwd` after Grok exits and attaches `bridge_checks`.
- `--from-research`: Mode C handoff — forks from `state.research_session_id` (`--fork-session`) without mutating the debate session.
- `--resume-last`: resumes an interrupted (`max_turn_requests` / `124` / `125`) session using the auto-persisted `session_id` without incrementing `review_round` (capped at 1 `max_turn_requests` resume; a 2nd triggers exit code `3`).
- `--worktree <name>`: isolates risky changes in a git worktree.

### Step A3 — Gemini Independent Review & Verification
**Never accept Grok's self-report or `exit=0` at face value.** Independently inspect `git_status`, `crlf_files`, `git diff`, modified files, and run builds, unit tests, and scientific/numerical sanity checks yourself.

### Step A4 — Bounded Revision & Circuit-Breaker Gate
- **PASS**: Accept and continue.
- **NEEDS REVISION**: Write `<scratch>/review_<k>.md` and run `grok_bridge.py exec --state <state.json> --revision --prompt-file <review_k.md> --out <exec_rev_k.md>` (hard stop at `max_review_rounds`, default `2`, exit code `3`).
- **CIRCUIT BREAKER**: If a batch stalls (`125`), times out (`124`), or hits `max_turn_requests` after 1 resume (`3`), **do not loop blindly** — either split into a smaller batch or implement directly as Gemini and verify with `grok_bridge.py review --git-diff`!

---

## Mode B: Complex Research Route Debate → Gemini Synthesis

### Anti-Anchoring & Anti-Loop Invariants
- **Blind Round 0**: Write `<scratch>/problem.md` neutrally (no Gemini solution hints) and write `<scratch>/gemini_r0.md` BEFORE invoking `grok_bridge.py propose`.
- **Strict Read-Only & Round Cap**: Default `--max-rounds 2` (hard ceiling `3`, exit `3`). Stop early on `VERDICT: CONVERGED` (`should_synthesize_now: true`), initial Round 0 agreement (`0/2`), or repetitive arguments.

### Step B1 — Round 0 Independent Proposals
```bash
python3 ~/.gemini/config/skills/gemini-grok-collab/scripts/grok_bridge.py propose \
  --cwd /path/to/workspace \
  --state /path/to/scratch/debate_state.json \
  --topic "research-topic" \
  --max-rounds 2 \
  --prompt-file /path/to/scratch/problem.md \
  --out /path/to/scratch/grok_r0.md
```
Add `--add-dir /path/to/external/repo` for multi-repo analysis or `--no-web` for purely local codebase reviews.

### Step B2 — Independent Fact-Check & Bounded Cross-Critique (Rounds 1..K)
1. Independently verify Grok's decisive empirical claims (benchmarks, versions, licenses, APIs, code facts) before conceding or challenging.
2. If Round 0 already converges on core route, skip debate (`0/2`) and proceed directly to Step B3.
3. Otherwise write `<scratch>/gemini_debate_r1.md` and run:
```bash
python3 ~/.gemini/config/skills/gemini-grok-collab/scripts/grok_bridge.py debate \
  --state /path/to/scratch/debate_state.json \
  --prompt-file /path/to/scratch/gemini_debate_r1.md \
  --out /path/to/scratch/grok_debate_r1.md
```

### Step B3 — Gemini Synthesis & Mandatory Dual Delivery
Synthesize using [Template 6](./references/prompt-templates.md#template-6-gemini-final-synthesis-report-mode-b) (problem & constraints, initial route comparison, rounds/convergence status, agreements, disagreements & falsifiers, recommended optimal/hybrid route & verification plan):
- **Formal Artifact**: Write the full Markdown report as an artifact.
- **Inline Chat Highlights (Required)**: Present a structured high-signal executive summary directly in chat — never reply with only bare file links.

---

## Reverse Code Review (`review`)

When Gemini implements directly (e.g., tightly coupled packages or after a Mode A circuit break), preserve dual-model rigor by running Grok as a read-only diff auditor:

```bash
python3 ~/.gemini/config/skills/gemini-grok-collab/scripts/grok_bridge.py review \
  --cwd /path/to/workspace \
  --git-diff \
  --state /path/to/scratch/review_state.json \
  --out /path/to/scratch/grok_review.md
```
(Or pass `--diff-file /path/to/patch.diff` and optional `--prompt-file` with focus questions.)

---

## Verification, Diagnostics & Exit Codes

```bash
python3 ~/.gemini/config/skills/gemini-grok-collab/scripts/grok_bridge.py check
python3 ~/.gemini/config/skills/gemini-grok-collab/scripts/grok_bridge.py check --live
python3 ~/.gemini/config/skills/gemini-grok-collab/scripts/grok_bridge.py status --state /path/to/scratch/state.json
```

| Code | Meaning | Required Action |
| :--- | :--- | :--- |
| `0` | Success | Inspect `result`, `session_id`, `git_status`, `crlf_files`, `bridge_checks`, and `should_synthesize_now` |
| `1` | Grok CLI / API error or `max_turn_requests` | Inspect `error`, `stop_reason`, `trace_file`, and auto-saved `session_id`; for `max_turn_requests`, resume **once** via `--resume-last` with a write-now brief |
| `2` | Invalid arguments / missing file / missing auth | Fix flags, check `~/.grok/cursor_api_key.env`, or retry with `BypassSandbox: true` if sandbox blocked `~/.grok` or `/mnt/c` |
| `3` | Round / revision / resume circuit breaker triggered | **Do not retry.** Synthesize (Mode B), split batch, or finish directly as Gemini + `review` (Mode A) |
| `124` | Hard execution timeout | Inspect `trace_file`, `last_tool`, and saved `session_id`; resume once if meaningful progress was made, otherwise shrink batch or switch to Gemini + `review` |
| `125` | Stream stall timeout (`--stall-timeout`) | Process produced zero events for too long and was cleanly terminated; inspect `trace_file`/`last_tool`, lower batch scope or switch to Gemini + `review` |
