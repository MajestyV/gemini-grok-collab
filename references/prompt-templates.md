# Prompt & Report Templates for `gemini-grok-collab`

Use these structured templates to keep Gemini ↔ Grok exchanges concise, rigorous, evidence-driven, and easy to synthesize.

---

## Template 1: Round 0 Neutral Problem Brief & Gemini Proposal Schema

Write `<scratch>/problem.md` neutrally (do **not** leak Gemini's preferred solution):

```markdown
# Research / Architecture Problem

## Objective
<Clear statement of what we want to solve, discover, or design.>

## Constraints & Non-Negotiables
- Environment / Hardware / Compute / Latency budget: <...>
- Compatibility / Data / Theoretical constraints: <...>
- Out of scope: <...>

## Context & References
- Relevant workspace files / directories: `<path1>`, `<path2>`
- Existing baseline / prior findings: <...>

## Evaluation Criteria
- Primary metric(s): <...>
- Secondary trade-offs (complexity, maintainability, reproducibility, cost): <...>
```

Before invoking `grok_bridge.py propose`, write Gemini's own blind proposal to `<scratch>/gemini_r0.md` using the same 5 sections Grok uses:
1. Core Technical Route & Hypothesis
2. Step-by-Step Methodology / Architecture
3. Key Assumptions & Dependencies
4. Strengths, Trade-offs & Failure Modes
5. Concrete Verification / Experiment Plan

---

## Template 2: Round 1 Cross-Critique Prompt (Gemini → Grok)

> **Pre-Critique Rule**: Independently fact-check Grok's decisive empirical claims (benchmarks, papers, licenses, or code facts) via `search_web` or file inspection before adopting or challenging them.

Write `<scratch>/gemini_debate_r1.md`:

```markdown
## Gemini's Independent Proposal (Round 0 Summary)
- **Core Route**: <2-4 sentences>
- **Key Steps / Architecture**: <concise bullet list>
- **Core Assumptions & Trade-offs**: <concise bullet list>
- **Verification Plan**: <concise bullet list>

## Gemini's Assessment of Grok's Round 0 Proposal
### What I Agree With
- <Specific strong point in Grok's route and why>

### Technical Critiques & Divergences
1. **<Issue / Divergence 1>**: <Concrete flaw, risk, or trade-off with reasoning/evidence>
2. **<Issue / Divergence 2>**: <...>

### Key Questions to Resolve
- <Targeted technical question and falsifiable criterion/metric whose answer determines the better route>
```

---

## Template 3: Round 2 Final-Defense Prompt (Only If Unconverged)

Write `<scratch>/gemini_debate_r2.md`:

```markdown
## Settled Points (No Further Discussion Needed)
- <Bullet list of points both sides now agree on>

## Remaining Unresolved Disagreements
1. **<Unresolved Point 1>**
   - Gemini's view: <...>
   - Grok's Round 1 view: <...>
   - Remaining question / counter-evidence: <...>

## Request for Final Round
Address ONLY the unresolved disagreement(s) above. Do not repeat settled points.
State your final recommendation and the decisive experiment/metric that would falsify the weaker option.
```

---

## Template 4: Grok Execution Assignment (Mode A)

Write `<scratch>/task_<n>.md`:

```markdown
# Implementation Assignment: <Subtask Title>

## Goal
<Exact desired outcome>

## Scope & Files
- Keep each batch compact (typically ≤ 5–8 tightly coupled files).
- Target files to edit/create:
  - `<path/to/file1>` — <what to change>
  - `<path/to/file2>` — <what to create>
- Do NOT modify: <files or modules outside scope>
- Write target files promptly (start writing by turn 2–4; key style/interface excerpts are embedded below so you do not need to re-read the entire repository).
- Cross-OS note (when running Windows `grok.exe` from WSL2): write UTF-8 with Unix LF (`\n`), do NOT create POSIX symlinks via Windows tools, and defer Linux/conda test execution to Gemini (or pass `--no-shell` + `--accept-cmd`).

## Embedded Interface / Style Excerpts (Provided by Gemini)
- <Paste concise relevant signatures, style rules, or existing patterns here>

## Technical Specification & Contracts
- <Function signatures, data schemas, algorithms, parameters, or edge cases>
- <Dependencies / conventions to follow>

## Acceptance Criteria & Verification
Run and verify all of the following before finishing:
1. `<exact test / lint / validation command>`
2. <Specific expected behavior or numerical tolerance>
```

---

## Template 5: Post-Review Revision Prompt (Mode A)

Write `<scratch>/review_<k>.md`:

```markdown
# Targeted Revision Request (Round <k>/<max>)

Gemini independently inspected the diff and ran verification. Please fix ONLY the findings below without unrelated refactoring.

## Required Fixes
1. **[Must Fix] `<file>:<line>` — <Issue summary>**
   - Observed: <exact error / failing test / bug>
   - Expected: <exact required behavior>
2. **[Must Fix] ...**

## Re-Verification Required
After applying fixes, re-run:
- `<command 1>`
- `<command 2>`
Report the exact updated outputs.
```

---

## Template 6: Gemini Final Synthesis Report (Mode B)

**Dual-Delivery Rule**: For substantial research/architecture reports, write the complete Template 6 report as a Markdown Artifact (and optionally a clean file in the user's report directory) **AND always present a structured inline executive summary directly in the chat response** (covering headline conclusions, key comparison highlights, core consensus & resolved disagreements, optimal recommended route, and open decisions/next steps). Never leave the user with only bare file links.

Present this structure in the report (or directly in chat for concise topics):

```markdown
# 多智能体协同技术路线整合报告：<主题>

- **协同配置**：Antigravity (Gemini) × Cursor/Grok CLI (`grok-4.7`, `effort=high`)
- **讨论轮次**：`X / Y`（状态：`提前收敛` / `达到轮次上限后整合` / `初始即一致`）

## 1. 问题定义与核心约束
- 目标：...
- 关键约束与评估指标：...

## 2. 双方初始技术路线对比
| 维度 | Gemini 初始路线 | Grok 初始路线 |
| :--- | :--- | :--- |
| 核心思路 | ... | ... |
| 关键假设 | ... | ... |
| 主要优势 | ... | ... |
| 主要风险/局限 | ... | ... |

## 3. 双方共识点（Agreements）
1. ...
2. ...

## 4. 核心分歧点与权衡分析（Disagreements & Trade-offs）
| 分歧议题 | Gemini 观点与依据 | Grok 观点与依据 | 决定性判定条件 |
| :--- | :--- | :--- | :--- |
| ... | ... | ... | ... |

## 5. Gemini 最终推荐最优路线
- **推荐方案**：`<采用 Gemini 路线 / 采用 Grok 路线 / 融合路线（具体说明取舍）>`
- **推荐理由**：
  1. ...
  2. ...
- **风险缓解措施**：
  - ...
- **可执行验证计划与下一步**：
  1. ...
  2. （可选）如确认此路线，可立即进入 **Mode A（Gemini 拆解 → Grok 实现 → Gemini 审查）** 落地执行（或通过 `exec --from-research` 复用 Mode B 缓存）。
```

---

## Template 7: Reverse Adversarial Code Review (`review` Subcommand)

Use when Gemini implemented changes directly (e.g., tightly coupled packages or after a Mode A circuit breaker) and wants Grok to audit the diff read-only. Write `<scratch>/review_focus.md` (optional alongside `--git-diff` or `--diff-file`):

```markdown
# Reverse Code Review Brief: <Module / Change Title>

## Context & Design Contract
- Goal of changes: <...>
- Non-negotiable invariants (compatibility, scientific/numerical accuracy, OS portability, security): <...>

## Specific Audit Questions
1. Are there any subtle edge cases, race conditions, path/OS bugs, or API mismatches?
2. Are any tests missing or overly coupled to one environment?
3. Are there any unintended side effects outside the intended scope?
```
