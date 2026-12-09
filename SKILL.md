---
name: gemini-grok-collab
description: >-
  Orchestrates multi-agent collaborative research and engineering between
  Antigravity (Gemini) and Cursor/Grok CLI (default: grok-4.7 with high
  reasoning effort). Use when the user asks to collaborate with Grok/Cursor CLI,
  delegate implementation to Grok under Gemini's planning and review
  (Plan -> Grok Execute -> Gemini Review), or run multi-agent technical route
  proposals and bounded debates with Gemini synthesizing agreements,
  disagreements, and the optimal recommendation.
---

# Gemini + Grok Multi-Agent Collaboration (`gemini-grok-collab`)

Coordinate **Antigravity (Gemini)** and **Cursor/Grok CLI (`grok-4.7`, `effort=high`)** as complementary agents through a deterministic bridge script:

- **Gemini (Antigravity)**: Planner, task decomposer, critical reviewer, verifier, and final synthesizer.
- **Grok (Cursor/Grok CLI)**: Independent technical counterpart (read-only research/debate) and autonomous implementation executor (bounded coding/experiments).

All Grok invocations MUST go through the helper script:
[grok_bridge.py](./scripts/grok_bridge.py)

Detailed prompt & report templates live in:
[prompt-templates.md](./references/prompt-templates.md)

---

## Runtime, Auth & Workspace Rules

1. **Default Model**: `grok-4.7` with `--effort high` (override via `--model`, `--effort`, or env vars `GROK_COLLAB_MODEL` / `GROK_COLLAB_EFFORT`).
2. **Credentials**: `grok_bridge.py` automatically loads `CURSOR_API_KEY` from the environment or `~/.grok/cursor_api_key.env` (`0600`). Never hardcode, echo, or paste API keys into commands, prompts, or reports.
3. **Sandbox & OS Handling**:
   - Local work (reading code, writing prompt files, `grok_bridge.py status`, running tests/diffs) runs inside the standard sandbox (`BypassSandbox: false`).
   - Networked Grok calls (`check --live`, `propose`, `debate`, `exec`) require outbound API access; on Windows, the standard sandbox may also block access to `~/.grok/bin/grok.exe` and `~/.grok/cursor_api_key.env`. If sandboxed execution blocks binary/credential/network access, run the single `grok_bridge.py <subcmd> ...` call with `BypassSandbox: true`.
   - **Windows UTF-8 & Python Command**: On Windows, invoke `python` (or `python -X utf8` for extra safety; `grok_bridge.py` now forces UTF-8 decoding/encoding internally so Chinese text and math/Unicode symbols do not fail on GBK/cp936 consoles).
4. **Headless Read-Only Mechanical Guards & Timeout Budget**:
   - Under `--permission-mode dontAsk` (`propose` / `debate`), Grok CLI allows `WebSearch` but aborts if Grok calls direct URL `Fetch`. `grok_bridge.py` now **mechanically removes `Fetch`** via `--disallowed-tools Fetch` (plus `--no-plan` and `--no-subagents`) by default and injects a bounded `WebSearch` budget into prompts — preventing `Fetch` permission crashes and nested-subagent stalls even with `--raw-prompt`. Use `--allow-fetch` (passes `--allow Fetch`) or `--allow-subagents` only if explicitly needed.
   - High-effort (`effort=high`) live-search research with `grok-4.7` typically takes **3–7 minutes** for Round 0 and **2–4 minutes** per debate round. Default research limits are `--timeout 600` and `--max-turns 10` (avoiding 300s timeouts and endless web-search loops); set `NotificationTimeoutSeconds: 600` when calling `run_command`.
5. **Keep User Workspace Clean**: Store prompt briefs, Grok raw outputs, and `state.json` under the conversation scratch directory (`<appDataDir>/brain/<conversation-id>/scratch/collab-<slug>/`), never as untracked clutter inside the user's git repository. (Polished final deliverables requested for a reports workspace may be written there cleanly.)
6. **Command Shape**: Invoke `python3` (Linux/macOS) or `python` (Windows) with the literal path to `grok_bridge.py <subcmd> ...` directly (no shell chains or `$(...)`) so commands remain clean and cleanly approvable.

---

## Mode Selection

Choose the mode based on task nature:

| Mode | When to Use | Flow |
| :--- | :--- | :--- |
| **Mode A: Plan → Execute → Review** | Clear engineering, coding, scripting, experiment execution, or refactoring tasks | Gemini plans & decomposes → Grok implements (`exec`) → Gemini independently verifies & reviews (max 2 revision loops) |
| **Mode B: Bounded Research Debate → Synthesis** | Complex research, architecture design, algorithm selection, or ambiguous technical trade-offs | Blind independent Round 0 proposals → Bounded cross-critique (default max 2 rounds, hard max 3) → Gemini synthesizes agreements, disagreements & recommended route |
| **Mode C: Research → Implementation (Hybrid)** | Complex tasks needing both route exploration and code/experiment delivery | Run **Mode B** → align/confirm optimal route with user if major choices exist → Run **Mode A** |

---

## Mode A: Plan → Grok Execute → Gemini Review

### Step A1 — Gemini Planning & Task Decomposition
1. Inspect the relevant files/codebase directly as Gemini.
2. Break the goal into cohesive, verifiable subtasks. For each subtask, write a self-contained **Task Brief** file (`<scratch>/task_<n>.md`) specifying:
   - Goal and exact scope (what to change and what NOT to touch)
   - Relevant file paths, interfaces, and constraints
   - Concrete acceptance criteria and verification commands Grok must run
   - See [prompt-templates.md](./references/prompt-templates.md#template-4-grok-execution-assignment-mode-a).

### Step A2 — Delegate Execution to Grok
Run `grok_bridge.py exec` (uses `--always-approve` plus default safety `--deny` guards for `rm -rf`, `git push`, `git reset --hard`, `sudo`):

```bash
python3 ~/.gemini/config/skills/gemini-grok-collab/scripts/grok_bridge.py exec \
  --cwd /path/to/workspace \
  --state /path/to/scratch/state.json \
  --topic "short-task-name" \
  --prompt-file /path/to/scratch/task_1.md \
  --out /path/to/scratch/exec_1.md
```

- For sequential dependent subtasks, pass `--resume <session_id>` (from previous JSON output) to preserve Grok's context and prompt cache.
- For risky or experimental edits in a git repo, add `--worktree <name>` so Grok edits an isolated git worktree.

### Step A3 — Gemini Independent Review & Verification
**Never accept Grok's self-report at face value.** As Gemini, independently:
1. Inspect actual changes (`git status`, `git diff`, and `read_file` on modified/created files).
2. Run build, lint, unit tests, or numerical sanity checks yourself in the sandbox.
3. Audit for correctness, edge cases, scientific/logical rigor, security, and unintended side effects.

### Step A4 — Bounded Revision Gate (Max 2 Rounds)
- **PASS**: Accept changes and move to the next subtask or report results to the user.
- **NEEDS REVISION**: Write a surgical review feedback file (`<scratch>/review_<k>.md`, referencing exact files/lines and failing checks) and invoke:

```bash
python3 ~/.gemini/config/skills/gemini-grok-collab/scripts/grok_bridge.py exec \
  --state /path/to/scratch/state.json \
  --revision \
  --prompt-file /path/to/scratch/review_1.md \
  --out /path/to/scratch/exec_rev_1.md
```

- **Hard Stop**: `grok_bridge.py` blocks `--revision` once `review_round >= max_review_rounds` (default `2`, exit code `3`). If issues remain after 2 revision rounds, either fix minor issues directly as Gemini or escalate to the user with a precise root-cause diagnosis.

---

## Mode B: Complex Research Route Debate → Gemini Synthesis

### Anti-Anchoring & Anti-Loop Invariants
- **Blind Round 0**: Gemini MUST write its own independent technical route (`gemini_r0.md`) BEFORE seeing Grok's Round 0 proposal, and MUST NOT include Gemini's proposal in Grok's Round 0 prompt. This eliminates sycophancy and anchoring bias.
- **Read-Only Debate**: `propose` and `debate` run Grok with `--permission-mode dontAsk`, allowing code inspection and web search while blocking file mutations.
- **Strict Round Cap**: Default `--max-rounds 2` (hard ceiling `3`, enforced mechanically by `grok_bridge.py`). Never exceed the cap.
- **Early Exit**: Stop immediately before reaching the round cap if Grok returns `VERDICT: CONVERGED` (`should_synthesize_now: true`), or if Gemini observes that no new technical evidence/arguments were introduced (circular repetition).

### Step B1 — Round 0: Independent Technical Route Proposals
1. Inspect the problem and workspace context. Write a neutral problem statement (`<scratch>/problem.md`) containing only objectives, constraints, data/code pointers, and evaluation criteria — **no Gemini solution hints**.
2. Independently write Gemini's own technical route to `<scratch>/gemini_r0.md` using the Round 0 schema in [prompt-templates.md](./references/prompt-templates.md#template-1-round-0-neutral-problem-brief--gemini-proposal-schema).
3. Request Grok's independent proposal:

```bash
python3 ~/.gemini/config/skills/gemini-grok-collab/scripts/grok_bridge.py propose \
  --cwd /path/to/workspace \
  --state /path/to/scratch/debate_state.json \
  --topic "research-topic" \
  --max-rounds 2 \
  --prompt-file /path/to/scratch/problem.md \
  --out /path/to/scratch/grok_r0.md
```

### Step B2 — Rounds 1..K: Bounded Cross-Critique
1. **Independent Fact-Check Before Critique**: Before conceding or challenging, independently verify Grok's decisive empirical claims (benchmark numbers, paper results, license/compliance terms, or codebase facts) via `search_web` or local inspection. Adopt verified corrections explicitly and reject unverified/erroneous claims with counter-evidence.
2. Compare `gemini_r0.md` and `grok_r0.md`.
   - If both proposals already agree on the core technical route and only differ on trivial details, skip debate (0 rounds) and go straight to Step B3!
3. Otherwise, write `<scratch>/gemini_debate_r1.md` containing:
   - Gemini's Round 0 route (concise summary)
   - Specific strengths Gemini agrees with in Grok's route
   - Targeted technical challenges / blind spots / counter-evidence against Grok's route
   - Specific questions (and falsifiable decision criteria) where evidence/trade-offs diverge
4. Run Round 1 debate (automatically resumes Grok's research session in the same `--cwd`):

```bash
python3 ~/.gemini/config/skills/gemini-grok-collab/scripts/grok_bridge.py debate \
  --state /path/to/scratch/debate_state.json \
  --prompt-file /path/to/scratch/gemini_debate_r1.md \
  --out /path/to/scratch/grok_debate_r1.md
```

5. Check the JSON response fields: `verdict`, `debate_status`, `should_synthesize_now`, `remaining_debate_rounds`.
   - If `should_synthesize_now` is `true` → proceed immediately to **Step B3**.
   - If `false` AND genuine unresolved technical disagreement with new angles remains → independently verify any new claims, write `<scratch>/gemini_debate_r2.md` focused **strictly on unresolved points** (do not re-litigate settled points, and state falsification gates), and run `debate` one final time.
   - If arguments are merely repeating → stop early and proceed to **Step B3**.

### Step B3 — Gemini Final Synthesis & Dual Delivery
Synthesize the full record into a clear, objective decision report using the exact structure in [prompt-templates.md](./references/prompt-templates.md#template-6-gemini-final-synthesis-report-mode-b), ensuring EVERY report explicitly includes:

1. **问题定义与约束 (Problem & Constraints)**
2. **双方初始路线对比 (Gemini vs. Grok Route Overview)**
3. **讨论轮次与收敛状态 (Debate Rounds & Convergence Status)** — e.g. `1/2（提前收敛）` or `2/2（收敛 / CONVERGED）` or `2/2（达到上限后整合）`
4. **双方共识点 (Points of Agreement)**
5. **核心分歧点与权衡分析 (Points of Disagreement & Trade-offs)** — fairly presenting both Gemini's and Grok's strongest arguments and the exact assumptions/metrics/falsifiers that distinguish them
6. **Gemini 最终推荐最优路线 (Recommended Optimal Route)** — selecting Gemini's route, Grok's route, or a clearly justified **hybrid route**, with concrete risk mitigations, verification gates, and actionable next steps (offering to execute via Mode A if appropriate).

**Mandatory Dual Delivery for Long Research Reports**:
- **Formal Report**: Write the full detailed report as a Markdown Artifact (and also save a clean deliverable copy in the user's report workspace when appropriate).
- **Inline Chat Highlights (Required)**: NEVER respond with only bare file links! Directly present a well-structured, high-signal executive summary in the chat response itself — covering core conclusions, key comparative takeaways/tables, major Gemini vs. Grok consensus & resolved trade-offs, and the recommended optimal route + next-step decisions — so the user gets immediate value in chat while retaining the full report for deep reading and archiving.

---

## Verification & Troubleshooting

Check setup health (local check runs sandboxed; `--live` tests real API round-trip):

```bash
python3 ~/.gemini/config/skills/gemini-grok-collab/scripts/grok_bridge.py check
python3 ~/.gemini/config/skills/gemini-grok-collab/scripts/grok_bridge.py check --live
```

Inspect active collaboration progress and token usage:

```bash
python3 ~/.gemini/config/skills/gemini-grok-collab/scripts/grok_bridge.py status \
  --state /path/to/scratch/debate_state.json
```

### Exit Codes
| Code | Meaning | Required Action |
| :--- | :--- | :--- |
| `0` | Success | Read JSON `result`, `session_id`, `usage`, and `should_synthesize_now` |
| `1` | Grok CLI / API error | Inspect `error` & `stderr`. If `stderr` shows `permission required: Fetch: ...` under `dontAsk`, ensure `--allow-fetch` is omitted (default mechanically strips `Fetch` via `--disallowed-tools Fetch`) and retry once; if transient network error, retry once, else report to user |
| `2` | Invalid arguments / missing file / missing auth | Fix flags, check `~/.grok/cursor_api_key.env`, or on Windows retry with `BypassSandbox: true` if sandbox hid `~/.grok/bin/grok.exe` |
| `3` | Round limit or convergence guard triggered | **Do not retry.** Proceed directly to Gemini Synthesis (Mode B) or direct fix / user escalation (Mode A) |
| `124` | Execution timeout | Raise `--timeout` (e.g., `600`s) and tighten `--max-turns` (e.g., `8–10`) + WebSearch budget, or break the task into smaller subtasks |
