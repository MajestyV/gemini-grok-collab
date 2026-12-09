#!/usr/bin/env python3
"""
Bridge CLI for Antigravity (Gemini) <-> Cursor/Grok CLI multi-agent collaboration.

Responsibilities:
- Securely load CURSOR_API_KEY from environment or ~/.grok/cursor_api_key.env (0600).
- Invoke Grok CLI (default: model=grok-4.7, reasoning_effort=high) in headless JSON mode.
- Enforce role-appropriate tool permissions:
  - propose / debate: read-only research mode (--permission-mode dontAsk)
  - exec: autonomous implementation mode (--always-approve + safety --deny guardrails)
- Track session IDs, working directories, token usage, and strict round limits in a
  persistent JSON state file to prevent unbounded debate or review loops.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

DEFAULT_MODEL = os.environ.get("GROK_COLLAB_MODEL", "grok-4.7")
DEFAULT_EFFORT = os.environ.get("GROK_COLLAB_EFFORT", "high")
DEFAULT_ENV_FILE = os.environ.get(
    "GROK_COLLAB_ENV_FILE",
    os.path.expanduser("~/.grok/cursor_api_key.env"),
)

DEFAULT_MAX_DEBATE_ROUNDS = 2
HARD_MAX_DEBATE_ROUNDS = 3
DEFAULT_MAX_REVIEW_ROUNDS = 2
HARD_MAX_REVIEW_ROUNDS = 3

DEFAULT_RESEARCH_MAX_TURNS = 10
DEFAULT_EXEC_MAX_TURNS = 35
DEFAULT_RESEARCH_TIMEOUT = 600
DEFAULT_EXEC_TIMEOUT = 600

DEFAULT_EXEC_DENY_RULES = [
    "Bash(rm -rf *)",
    "Bash(git push*)",
    "Bash(git reset --hard*)",
    "Bash(sudo *)",
]

VERDICT_RE = re.compile(
    r"(?im)^\s*(?:\*{0,2})VERDICT(?:\*{0,2})\s*[:：]\s*(?:\*{0,2})(CONVERGED|OPEN_DISAGREEMENT)(?:\*{0,2})\b"
)


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def emit_json(payload: dict[str, Any], exit_code: int = 0) -> None:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    sys.exit(exit_code)


def resolve_grok_bin(explicit: str | None = None) -> str:
    candidates = [
        explicit,
        os.environ.get("GROK_CLI_BIN"),
        shutil.which("grok"),
        shutil.which("grok.exe"),
        shutil.which("cursor-agent"),
        shutil.which("cursor-agent.exe"),
        os.path.expanduser("~/.grok/bin/grok.exe"),
        os.path.expanduser("~/.grok/bin/grok"),
        os.path.expanduser("~/.local/bin/grok.exe"),
        os.path.expanduser("~/.local/bin/grok"),
    ]
    for candidate in candidates:
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    emit_json(
        {
            "ok": False,
            "error": "Grok/Cursor CLI binary not found. Expected `grok` or `cursor-agent` in PATH.",
        },
        exit_code=2,
    )
    raise AssertionError("unreachable")


def load_env_with_auth(env_file: str) -> tuple[dict[str, str], str]:
    env = os.environ.copy()
    env["GROK_DISABLE_AUTOUPDATER"] = "1"
    auth_source = "none"

    if env.get("CURSOR_API_KEY"):
        auth_source = "env:CURSOR_API_KEY"
    elif env_file and os.path.isfile(env_file):
        try:
            with open(env_file, "r", encoding="utf-8") as fh:
                for raw_line in fh:
                    line = raw_line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    key, val = line.split("=", 1)
                    key = key.strip()
                    val = val.strip().strip('"').strip("'")
                    if key and val and key not in env:
                        env[key] = val
            if env.get("CURSOR_API_KEY"):
                auth_source = f"file:{env_file}"
            elif env.get("XAI_API_KEY"):
                auth_source = f"file:{env_file}(XAI_API_KEY)"
        except OSError as exc:
            emit_json(
                {
                    "ok": False,
                    "error": f"Failed to read credentials file {env_file}: {exc}",
                },
                exit_code=2,
            )
    elif env.get("XAI_API_KEY"):
        auth_source = "env:XAI_API_KEY"
    elif os.path.isfile(os.path.expanduser("~/.grok/auth.json")):
        auth_source = "file:~/.grok/auth.json"

    return env, auth_source


def read_prompt_text(prompt: str | None, prompt_file: str | None) -> str:
    if prompt_file:
        path = Path(prompt_file)
        if not path.is_file():
            emit_json(
                {"ok": False, "error": f"Prompt file not found: {prompt_file}"},
                exit_code=2,
            )
        text = path.read_text(encoding="utf-8").strip()
    elif prompt is not None:
        text = prompt.strip()
    elif not sys.stdin.isatty():
        text = sys.stdin.read().strip()
    else:
        text = ""

    if not text:
        emit_json(
            {
                "ok": False,
                "error": "No prompt provided. Use --prompt-file, --prompt, or pipe via stdin.",
            },
            exit_code=2,
        )
    return text


def load_state(state_path: Path) -> dict[str, Any]:
    if not state_path.is_file():
        return {}
    try:
        return json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        emit_json(
            {"ok": False, "error": f"Failed to parse state file {state_path}: {exc}"},
            exit_code=2,
        )
        raise AssertionError("unreachable")


def save_state(state_path: Path, state: dict[str, Any]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = state_path.with_suffix(state_path.suffix + ".tmp")
    tmp_path.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    os.replace(tmp_path, state_path)


def git_changed_files(cwd: str) -> list[str] | None:
    try:
        proc = subprocess.run(
            ["git", "status", "--short"],
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        if proc.returncode != 0:
            return None
        return [line for line in proc.stdout.splitlines() if line.strip()]
    except Exception:
        return None


def detect_verdict(text: str) -> str:
    matches = list(VERDICT_RE.finditer(text))
    if not matches:
        return "UNSPECIFIED"
    return matches[-1].group(1).upper()


def invoke_grok(
    *,
    grok_bin: str,
    env: dict[str, str],
    prompt_text: str,
    cwd: str,
    model: str,
    effort: str,
    mode: str,
    max_turns: int,
    timeout_secs: int,
    resume_session_id: str | None = None,
    no_web: bool = False,
    allow_fetch: bool = False,
    allow_subagents: bool = False,
    with_memory: bool = False,
    deny_rules: list[str] | None = None,
    worktree: str | None = None,
    worktree_ref: str | None = None,
) -> dict[str, Any]:
    tmp_fd, tmp_prompt_path = tempfile.mkstemp(prefix="grok_collab_", suffix=".md")
    try:
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as fh:
            fh.write(prompt_text)

        cmd: list[str] = [
            grok_bin,
            "--prompt-file",
            tmp_prompt_path,
            "--cwd",
            cwd,
            "-m",
            model,
            "--reasoning-effort",
            effort,
            "--output-format",
            "json",
            "--no-auto-update",
            "--max-turns",
            str(max_turns),
        ]

        if not with_memory:
            cmd.append("--no-memory")

        if resume_session_id:
            cmd.extend(["-r", resume_session_id])

        if mode in ("propose", "debate"):
            cmd.extend(["--permission-mode", "dontAsk", "--no-plan"])
            if not allow_subagents:
                cmd.append("--no-subagents")
            if no_web:
                cmd.append("--disable-web-search")
            elif allow_fetch:
                cmd.extend(["--allow", "Fetch"])
            else:
                cmd.extend(["--disallowed-tools", "Fetch"])
        elif mode == "exec":
            cmd.append("--always-approve")
            for rule in deny_rules or []:
                cmd.extend(["--deny", rule])
            if worktree:
                cmd.append(f"--worktree={worktree}")
                if worktree_ref:
                    cmd.extend(["--worktree-ref", worktree_ref])
            if no_web:
                cmd.append("--disable-web-search")
        else:
            raise ValueError(f"Unknown mode: {mode}")

        try:
            proc = subprocess.run(
                cmd,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_secs,
            )
        except subprocess.TimeoutExpired:
            return {
                "ok": False,
                "error": f"Grok CLI timed out after {timeout_secs}s.",
                "exit_code": 124,
            }

        stdout_str = proc.stdout.strip()
        stderr_str = proc.stderr.strip()

        parsed: dict[str, Any] | None = None
        if stdout_str:
            try:
                parsed = json.loads(stdout_str)
            except json.JSONDecodeError:
                # Fallback: try extracting the last JSON object if extraneous lines appeared
                lines = [ln for ln in stdout_str.splitlines() if ln.strip()]
                for idx in range(len(lines) - 1, -1, -1):
                    if lines[idx].lstrip().startswith("{"):
                        try:
                            parsed = json.loads("\n".join(lines[idx:]))
                            break
                        except json.JSONDecodeError:
                            continue

        if proc.returncode != 0:
            err_msg = (
                (parsed or {}).get("message")
                or (parsed or {}).get("error")
                or stderr_str
                or stdout_str
                or f"Grok CLI exited with code {proc.returncode}"
            )
            return {
                "ok": False,
                "error": err_msg,
                "exit_code": proc.returncode,
                "stderr": stderr_str,
                "partial_text": (parsed or {}).get("text"),
                "raw": parsed,
            }

        if not parsed:
            return {
                "ok": False,
                "error": "Grok CLI succeeded but returned non-JSON stdout.",
                "exit_code": 1,
                "stdout": stdout_str[:2000],
                "stderr": stderr_str[:2000],
            }

        if parsed.get("type") == "error" or parsed.get("is_error") is True:
            return {
                "ok": False,
                "error": parsed.get("message")
                or parsed.get("error")
                or parsed.get("subtype")
                or "Grok reported an execution error.",
                "exit_code": 1,
                "stop_reason": parsed.get("stopReason"),
                "session_id": parsed.get("sessionId") or parsed.get("session_id"),
                "result": parsed.get("result") or parsed.get("text"),
                "usage": parsed.get("usage"),
                "stderr": stderr_str,
            }

        return {
            "ok": True,
            "session_id": parsed.get("sessionId") or parsed.get("session_id"),
            "request_id": parsed.get("requestId") or parsed.get("request_id"),
            "cwd": parsed.get("cwd") or cwd,
            "stop_reason": parsed.get("stopReason"),
            "num_turns": parsed.get("num_turns"),
            "duration_ms": parsed.get("duration_ms"),
            "models_used": list((parsed.get("modelUsage") or {}).keys()),
            "usage": parsed.get("usage"),
            "result": parsed.get("result") or parsed.get("text") or "",
            "thought_excerpt": (parsed.get("thought") or "")[:1000],
            "stderr": stderr_str,
        }
    finally:
        if os.path.exists(tmp_prompt_path):
            try:
                os.unlink(tmp_prompt_path)
            except OSError:
                pass


def build_propose_prompt(
    user_prompt: str, raw: bool, no_web: bool = False, allow_fetch: bool = False
) -> str:
    if raw:
        return user_prompt
    if no_web:
        web_guard = ""
    elif allow_fetch:
        web_guard = (
            "Research budget: keep web queries/fetches concise (at most 4–6 targeted lookups) "
            "so you complete well within turn and timeout limits.\n\n"
        )
    else:
        web_guard = (
            "Headless tool constraint: You may use WebSearch (budget at most 4–6 targeted queries); "
            "direct URL Fetch is disabled in read-only mode so rely on WebSearch and local inspection.\n\n"
        )
    return (
        "You are participating in a multi-agent technical research collaboration with Gemini "
        "(you are Grok, operating in READ-ONLY research mode — do not attempt to modify files).\n"
        "This is Round 0 (Independent Proposal). Formulate your own rigorous, independent "
        "technical route based on the problem and codebase/evidence.\n\n"
        f"{web_guard}"
        "Structure your response clearly with these sections:\n"
        "1. Core Technical Route & Hypothesis\n"
        "2. Step-by-Step Methodology / Architecture\n"
        "3. Key Assumptions & Dependencies\n"
        "4. Strengths, Trade-offs & Failure Modes\n"
        "5. Concrete Verification / Experiment Plan\n\n"
        "--- TASK / RESEARCH PROBLEM ---\n"
        f"{user_prompt}\n"
    )


def build_debate_prompt(
    user_prompt: str,
    round_num: int,
    max_rounds: int,
    raw: bool,
    no_web: bool = False,
    allow_fetch: bool = False,
) -> str:
    if raw:
        return user_prompt
    if no_web:
        web_guard = ""
    elif allow_fetch:
        web_guard = (
            "Research budget: use web lookups only if needed (at most 2–4 targeted checks).\n\n"
        )
    else:
        web_guard = (
            "Headless tool constraint: Use WebSearch only if needed (at most 2–4 targeted queries); "
            "direct URL Fetch is disabled in read-only mode.\n\n"
        )
    final_note = (
        "THIS IS THE FINAL DEBATE ROUND. Focus strictly on unresolved disagreements, "
        "state your final technical position clearly, and name the exact experiment or "
        "evidence that would settle any remaining divergence."
        if round_num >= max_rounds
        else "Be intellectually honest: do NOT flatter or blindly concede. Defend strong "
        "technical points with concrete reasoning/evidence, and adopt improvements where warranted."
    )
    return (
        f"Multi-Agent Technical Debate — Round {round_num}/{max_rounds} (READ-ONLY mode).\n"
        f"{final_note}\n\n"
        f"{web_guard}"
        "Structure your reply with these exact sections:\n"
        "1. Points of Agreement (what you agree with in Gemini's route/critique)\n"
        "2. Points of Disagreement & Technical Justification (specific objections + evidence)\n"
        "3. Refined / Hybrid Proposal (your updated best route)\n"
        "4. Decisive Verification Criteria (what test/metric resolves open questions)\n"
        "5. Final line MUST be exactly one of:\n"
        "   VERDICT: CONVERGED\n"
        "   VERDICT: OPEN_DISAGREEMENT\n\n"
        "--- GEMINI'S POSITION & CRITIQUE ---\n"
        f"{user_prompt}\n"
    )


def build_exec_prompt(user_prompt: str, raw: bool, is_revision: bool) -> str:
    if raw:
        return user_prompt
    header = (
        "You are executing a targeted REVISION requested after Gemini's independent code review. "
        "Address every review finding cleanly, avoid unrelated refactors, and re-run verification."
        if is_revision
        else "You are the implementation/execution agent in a Gemini-planned, Grok-executed, "
        "Gemini-reviewed workflow. Implement the assigned plan accurately within scope and verify your work."
    )
    return (
        f"{header}\n\n"
        "When finished, conclude with a concise Execution Report containing:\n"
        "1. Summary of Changes\n"
        "2. Modified / Created Files (exact paths)\n"
        "3. Verification Commands Run & Observed Outputs\n"
        "4. Known Limitations, Edge Cases, or Follow-ups\n\n"
        "--- ASSIGNMENT ---\n"
        f"{user_prompt}\n"
    )


def cmd_check(args: argparse.Namespace) -> None:
    grok_bin = resolve_grok_bin(args.bin)
    env, auth_source = load_env_with_auth(args.env_file)
    model = args.model or DEFAULT_MODEL
    effort = args.effort or DEFAULT_EFFORT
    result: dict[str, Any] = {
        "ok": auth_source != "none",
        "grok_bin": grok_bin,
        "auth_source": auth_source,
        "default_model": model,
        "default_effort": effort,
    }
    if not result["ok"]:
        result["error"] = (
            "No authentication configured. Set CURSOR_API_KEY or create "
            f"{args.env_file} with CURSOR_API_KEY=..."
        )
        emit_json(result, exit_code=1)

    if args.live:
        cwd = os.path.realpath(args.cwd)
        ping = invoke_grok(
            grok_bin=grok_bin,
            env=env,
            prompt_text="Reply with only the single word PONG. Do not call any tools.",
            cwd=cwd,
            model=model,
            effort=effort,
            mode="propose",
            max_turns=2,
            timeout_secs=60,
            no_web=True,
        )
        result["live_check"] = ping
        result["ok"] = bool(ping.get("ok"))
        emit_json(result, exit_code=0 if result["ok"] else 1)

    emit_json(result, exit_code=0)


def cmd_propose(args: argparse.Namespace) -> None:
    grok_bin = resolve_grok_bin(args.bin)
    env, auth_source = load_env_with_auth(args.env_file)
    if auth_source == "none":
        emit_json(
            {"ok": False, "error": f"Missing auth. Configure {args.env_file} or CURSOR_API_KEY."},
            exit_code=2,
        )

    max_rounds = args.max_rounds
    if max_rounds < 0 or max_rounds > HARD_MAX_DEBATE_ROUNDS:
        emit_json(
            {
                "ok": False,
                "error": (
                    f"--max-rounds must be between 0 and {HARD_MAX_DEBATE_ROUNDS} "
                    f"(got {max_rounds}) to prevent unbounded debate loops."
                ),
            },
            exit_code=2,
        )

    cwd = os.path.realpath(args.cwd)
    model = args.model or DEFAULT_MODEL
    effort = args.effort or DEFAULT_EFFORT
    raw_prompt = read_prompt_text(args.prompt, args.prompt_file)
    full_prompt = build_propose_prompt(
        raw_prompt, args.raw_prompt, no_web=args.no_web, allow_fetch=args.allow_fetch
    )

    resp = invoke_grok(
        grok_bin=grok_bin,
        env=env,
        prompt_text=full_prompt,
        cwd=cwd,
        model=model,
        effort=effort,
        mode="propose",
        max_turns=args.max_turns,
        timeout_secs=args.timeout,
        no_web=args.no_web,
        allow_fetch=args.allow_fetch,
        allow_subagents=args.allow_subagents,
        with_memory=args.with_memory,
    )

    if not resp.get("ok"):
        emit_json(resp, exit_code=int(resp.get("exit_code") or 1))

    state_file_str = args.state
    if state_file_str:
        state_path = Path(state_file_str)
        state: dict[str, Any] = {
            "version": 1,
            "created_at": utc_now(),
            "updated_at": utc_now(),
            "topic": args.topic or raw_prompt[:120],
            "cwd": cwd,
            "model": model,
            "effort": effort,
            "research_session_id": resp.get("session_id"),
            "debate_round": 0,
            "max_debate_rounds": max_rounds,
            "debate_status": "proposed" if max_rounds > 0 else "round_limit_reached",
            "exec_session_id": None,
            "review_round": 0,
            "max_review_rounds": DEFAULT_MAX_REVIEW_ROUNDS,
            "history": [
                {
                    "phase": "propose",
                    "round": 0,
                    "timestamp": utc_now(),
                    "session_id": resp.get("session_id"),
                    "request_id": resp.get("request_id"),
                    "duration_ms": resp.get("duration_ms"),
                    "usage": resp.get("usage"),
                    "result": resp.get("result"),
                }
            ],
        }
        save_state(state_path, state)

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(resp.get("result", "") + "\n", encoding="utf-8")

    emit_json(
        {
            "ok": True,
            "phase": "propose",
            "round": 0,
            "max_debate_rounds": max_rounds,
            "remaining_debate_rounds": max_rounds,
            "session_id": resp.get("session_id"),
            "cwd": resp.get("cwd"),
            "model": model,
            "effort": effort,
            "models_used": resp.get("models_used"),
            "duration_ms": resp.get("duration_ms"),
            "usage": resp.get("usage"),
            "state_file": state_file_str,
            "out_file": args.out,
            "result": resp.get("result"),
        },
        exit_code=0,
    )


def cmd_debate(args: argparse.Namespace) -> None:
    grok_bin = resolve_grok_bin(args.bin)
    env, auth_source = load_env_with_auth(args.env_file)
    if auth_source == "none":
        emit_json(
            {"ok": False, "error": f"Missing auth. Configure {args.env_file} or CURSOR_API_KEY."},
            exit_code=2,
        )

    state_path = Path(args.state)
    state = load_state(state_path)
    if not state:
        emit_json(
            {
                "ok": False,
                "error": f"Debate state file not found or empty: {state_path}. Run `propose` first.",
            },
            exit_code=2,
        )

    current_round = int(state.get("debate_round", 0))
    max_rounds = int(state.get("max_debate_rounds", DEFAULT_MAX_DEBATE_ROUNDS))
    debate_status = state.get("debate_status", "proposed")

    if debate_status == "converged" and not args.override_converged:
        emit_json(
            {
                "ok": False,
                "error": (
                    f"Debate already converged at round {current_round}/{max_rounds}. "
                    "Proceed directly to Gemini Synthesis."
                ),
                "debate_status": debate_status,
                "round": current_round,
                "max_debate_rounds": max_rounds,
            },
            exit_code=3,
        )

    if current_round >= max_rounds:
        emit_json(
            {
                "ok": False,
                "error": (
                    f"Debate round limit reached ({current_round}/{max_rounds}). "
                    "Further debate rounds are blocked to prevent circular discussion. "
                    "Proceed directly to Gemini Synthesis."
                ),
                "debate_status": "round_limit_reached",
                "round": current_round,
                "max_debate_rounds": max_rounds,
            },
            exit_code=3,
        )

    session_id = args.resume or state.get("research_session_id")
    if not session_id:
        emit_json(
            {"ok": False, "error": "No research_session_id found in state file or --resume."},
            exit_code=2,
        )

    next_round = current_round + 1
    cwd = state.get("cwd") or os.path.realpath(args.cwd)
    model = args.model or state.get("model") or DEFAULT_MODEL
    effort = args.effort or state.get("effort") or DEFAULT_EFFORT

    raw_prompt = read_prompt_text(args.prompt, args.prompt_file)
    full_prompt = build_debate_prompt(
        raw_prompt,
        next_round,
        max_rounds,
        args.raw_prompt,
        no_web=args.no_web,
        allow_fetch=args.allow_fetch,
    )

    resp = invoke_grok(
        grok_bin=grok_bin,
        env=env,
        prompt_text=full_prompt,
        cwd=cwd,
        model=model,
        effort=effort,
        mode="debate",
        max_turns=args.max_turns,
        timeout_secs=args.timeout,
        resume_session_id=session_id,
        no_web=args.no_web,
        allow_fetch=args.allow_fetch,
        allow_subagents=args.allow_subagents,
        with_memory=args.with_memory,
    )

    if not resp.get("ok"):
        emit_json(resp, exit_code=int(resp.get("exit_code") or 1))

    verdict = detect_verdict(resp.get("result", ""))
    if verdict == "CONVERGED":
        new_status = "converged"
    elif next_round >= max_rounds:
        new_status = "round_limit_reached"
    else:
        new_status = "debating"

    state["debate_round"] = next_round
    state["debate_status"] = new_status
    state["updated_at"] = utc_now()
    state.setdefault("history", []).append(
        {
            "phase": "debate",
            "round": next_round,
            "timestamp": utc_now(),
            "session_id": resp.get("session_id") or session_id,
            "request_id": resp.get("request_id"),
            "verdict": verdict,
            "duration_ms": resp.get("duration_ms"),
            "usage": resp.get("usage"),
            "result": resp.get("result"),
        }
    )
    save_state(state_path, state)

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(resp.get("result", "") + "\n", encoding="utf-8")

    emit_json(
        {
            "ok": True,
            "phase": "debate",
            "round": next_round,
            "max_debate_rounds": max_rounds,
            "remaining_debate_rounds": max(0, max_rounds - next_round),
            "verdict": verdict,
            "debate_status": new_status,
            "should_synthesize_now": new_status in ("converged", "round_limit_reached"),
            "session_id": resp.get("session_id") or session_id,
            "cwd": resp.get("cwd"),
            "model": model,
            "effort": effort,
            "models_used": resp.get("models_used"),
            "duration_ms": resp.get("duration_ms"),
            "usage": resp.get("usage"),
            "state_file": str(state_path),
            "out_file": args.out,
            "result": resp.get("result"),
        },
        exit_code=0,
    )


def cmd_exec(args: argparse.Namespace) -> None:
    grok_bin = resolve_grok_bin(args.bin)
    env, auth_source = load_env_with_auth(args.env_file)
    if auth_source == "none":
        emit_json(
            {"ok": False, "error": f"Missing auth. Configure {args.env_file} or CURSOR_API_KEY."},
            exit_code=2,
        )

    state_path = Path(args.state) if args.state else None
    state: dict[str, Any] = load_state(state_path) if state_path else {}

    max_review_rounds = (
        args.max_review_rounds
        if args.max_review_rounds is not None
        else int(state.get("max_review_rounds", DEFAULT_MAX_REVIEW_ROUNDS))
    )
    if max_review_rounds < 0 or max_review_rounds > HARD_MAX_REVIEW_ROUNDS:
        emit_json(
            {
                "ok": False,
                "error": f"--max-review-rounds must be between 0 and {HARD_MAX_REVIEW_ROUNDS}.",
            },
            exit_code=2,
        )

    is_revision = bool(args.revision)
    if is_revision and state_path and state:
        cur_rev = int(state.get("review_round", 0))
        cap_rev = int(state.get("max_review_rounds", max_review_rounds))
        if cur_rev >= cap_rev:
            emit_json(
                {
                    "ok": False,
                    "error": (
                        f"Revision round limit reached ({cur_rev}/{cap_rev}). "
                        "Stop automated fix loops: fix directly as Gemini or escalate to user."
                    ),
                    "review_round": cur_rev,
                    "max_review_rounds": cap_rev,
                },
                exit_code=3,
            )

    resume_id = args.resume
    if not resume_id and is_revision and state.get("exec_session_id"):
        resume_id = state["exec_session_id"]

    cwd = (
        state.get("exec_cwd") or state.get("cwd")
        if (resume_id and state)
        else None
    ) or os.path.realpath(args.cwd)

    model = args.model or state.get("model") or DEFAULT_MODEL
    effort = args.effort or state.get("effort") or DEFAULT_EFFORT

    deny_rules: list[str] = []
    if not args.no_default_denies:
        deny_rules.extend(DEFAULT_EXEC_DENY_RULES)
    if args.deny:
        deny_rules.extend(args.deny)

    raw_prompt = read_prompt_text(args.prompt, args.prompt_file)
    full_prompt = build_exec_prompt(raw_prompt, args.raw_prompt, is_revision=is_revision)

    resp = invoke_grok(
        grok_bin=grok_bin,
        env=env,
        prompt_text=full_prompt,
        cwd=cwd,
        model=model,
        effort=effort,
        mode="exec",
        max_turns=args.max_turns,
        timeout_secs=args.timeout,
        resume_session_id=resume_id,
        no_web=args.no_web,
        with_memory=args.with_memory,
        deny_rules=deny_rules,
        worktree=args.worktree,
        worktree_ref=args.worktree_ref,
    )

    if not resp.get("ok"):
        emit_json(resp, exit_code=int(resp.get("exit_code") or 1))

    effective_cwd = resp.get("cwd") or cwd
    changed = git_changed_files(effective_cwd)

    new_review_round = int(state.get("review_round", 0)) + (1 if is_revision else 0)
    if state_path:
        if not state:
            state = {
                "version": 1,
                "created_at": utc_now(),
                "topic": args.topic or raw_prompt[:120],
                "cwd": cwd,
                "model": model,
                "effort": effort,
                "history": [],
            }
        state["updated_at"] = utc_now()
        state["exec_session_id"] = resp.get("session_id") or resume_id
        state["exec_cwd"] = effective_cwd
        state["review_round"] = new_review_round
        state["max_review_rounds"] = max_review_rounds
        state.setdefault("history", []).append(
            {
                "phase": "exec_revision" if is_revision else "exec",
                "review_round": new_review_round,
                "timestamp": utc_now(),
                "session_id": resp.get("session_id") or resume_id,
                "request_id": resp.get("request_id"),
                "stop_reason": resp.get("stop_reason"),
                "num_turns": resp.get("num_turns"),
                "duration_ms": resp.get("duration_ms"),
                "usage": resp.get("usage"),
                "git_status": changed,
                "result": resp.get("result"),
            }
        )
        save_state(state_path, state)

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(resp.get("result", "") + "\n", encoding="utf-8")

    emit_json(
        {
            "ok": True,
            "phase": "exec_revision" if is_revision else "exec",
            "review_round": new_review_round,
            "max_review_rounds": max_review_rounds,
            "remaining_review_rounds": max(0, max_review_rounds - new_review_round),
            "session_id": resp.get("session_id") or resume_id,
            "cwd": effective_cwd,
            "model": model,
            "effort": effort,
            "models_used": resp.get("models_used"),
            "stop_reason": resp.get("stop_reason"),
            "num_turns": resp.get("num_turns"),
            "duration_ms": resp.get("duration_ms"),
            "usage": resp.get("usage"),
            "git_status": changed,
            "state_file": str(state_path) if state_path else None,
            "out_file": args.out,
            "result": resp.get("result"),
        },
        exit_code=0,
    )


def cmd_status(args: argparse.Namespace) -> None:
    state_path = Path(args.state)
    state = load_state(state_path)
    if not state:
        emit_json({"ok": False, "error": f"State file not found: {state_path}"}, exit_code=2)

    total_in = 0
    total_out = 0
    total_cache = 0
    total_reasoning = 0
    total_duration_ms = 0
    rounds_summary: list[dict[str, Any]] = []
    for item in state.get("history", []):
        u = item.get("usage") or {}
        in_tok = int(u.get("input_tokens") or 0)
        out_tok = int(u.get("output_tokens") or 0)
        cache_tok = int(u.get("cache_read_input_tokens") or 0)
        reason_tok = int(u.get("reasoning_tokens") or 0)
        dur_ms = int(item.get("duration_ms") or 0)
        total_in += in_tok
        total_out += out_tok
        total_cache += cache_tok
        total_reasoning += reason_tok
        total_duration_ms += dur_ms
        rounds_summary.append(
            {
                "phase": item.get("phase"),
                "round": item.get("round")
                if item.get("round") is not None
                else item.get("review_round"),
                "verdict": item.get("verdict"),
                "duration_ms": dur_ms,
                "tokens": {
                    "uncached_input": in_tok,
                    "cache_read_input": cache_tok,
                    "output": out_tok,
                    "reasoning": reason_tok,
                },
            }
        )

    debate_round = int(state.get("debate_round", 0))
    max_debate = int(state.get("max_debate_rounds", DEFAULT_MAX_DEBATE_ROUNDS))
    review_round = int(state.get("review_round", 0))
    max_review = int(state.get("max_review_rounds", DEFAULT_MAX_REVIEW_ROUNDS))

    emit_json(
        {
            "ok": True,
            "state_file": str(state_path),
            "topic": state.get("topic"),
            "cwd": state.get("cwd"),
            "model": state.get("model"),
            "effort": state.get("effort"),
            "research_session_id": state.get("research_session_id"),
            "debate_round": debate_round,
            "max_debate_rounds": max_debate,
            "remaining_debate_rounds": max(0, max_debate - debate_round),
            "debate_status": state.get("debate_status"),
            "exec_session_id": state.get("exec_session_id"),
            "review_round": review_round,
            "max_review_rounds": max_review,
            "remaining_review_rounds": max(0, max_review - review_round),
            "history_count": len(state.get("history", [])),
            "total_duration_ms": total_duration_ms,
            "aggregate_tokens": {
                "uncached_input": total_in,
                "cache_read_input": total_cache,
                "output": total_out,
                "reasoning": total_reasoning,
            },
            "rounds": rounds_summary,
        },
        exit_code=0,
    )


def add_common_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--bin", default=None, help="Override grok/cursor-agent binary path")
    parser.add_argument(
        "--env-file",
        default=DEFAULT_ENV_FILE,
        help=f"Env file with CURSOR_API_KEY (default: {DEFAULT_ENV_FILE})",
    )
    parser.add_argument(
        "--model",
        default=None,
        help=f"Grok model ID (default: inherit from state or {DEFAULT_MODEL})",
    )
    parser.add_argument(
        "--effort",
        default=None,
        choices=["none", "minimal", "low", "medium", "high", "xhigh", "max"],
        help=f"Reasoning effort level (default: inherit from state or {DEFAULT_EFFORT})",
    )
    parser.add_argument("--cwd", default=os.getcwd(), help="Working directory for Grok")


def add_prompt_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--prompt", default=None, help="Inline prompt text")
    parser.add_argument("--prompt-file", default=None, help="Path to prompt markdown/text file")
    parser.add_argument(
        "--raw-prompt",
        action="store_true",
        help="Send prompt verbatim without role/format framing",
    )
    parser.add_argument("--out", default=None, help="Write Grok's text output to this file")
    parser.add_argument("--no-web", action="store_true", help="Disable web search/fetch tools")
    parser.add_argument(
        "--with-memory",
        action="store_true",
        help="Allow Grok cross-session memory (disabled by default for clean isolation)",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="grok_bridge.py",
        description="Gemini (Antigravity) <-> Grok (Cursor CLI) multi-agent collaboration bridge.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_check = sub.add_parser("check", help="Verify CLI, credentials, and optional live ping")
    add_common_args(p_check)
    p_check.add_argument("--live", action="store_true", help="Run a live PONG test call to Grok")
    p_check.set_defaults(func=cmd_check)

    p_prop = sub.add_parser(
        "propose", help="Round 0: independent read-only technical proposal from Grok"
    )
    add_common_args(p_prop)
    add_prompt_args(p_prop)
    p_prop.add_argument("--state", required=True, help="Path to JSON state file to create")
    p_prop.add_argument("--topic", default=None, help="Short label for this research task")
    p_prop.add_argument(
        "--max-rounds",
        type=int,
        default=DEFAULT_MAX_DEBATE_ROUNDS,
        help=f"Max debate rounds after Round 0 (default: {DEFAULT_MAX_DEBATE_ROUNDS}, max: {HARD_MAX_DEBATE_ROUNDS})",
    )
    p_prop.add_argument("--max-turns", type=int, default=DEFAULT_RESEARCH_MAX_TURNS)
    p_prop.add_argument("--timeout", type=int, default=DEFAULT_RESEARCH_TIMEOUT)
    p_prop.add_argument(
        "--allow-fetch",
        action="store_true",
        help="Allow direct URL Fetch tool in read-only mode (disabled by default via --disallowed-tools Fetch to prevent dontAsk aborts)",
    )
    p_prop.add_argument(
        "--allow-subagents",
        action="store_true",
        help="Allow Grok to spawn nested subagents during research (disabled by default via --no-subagents)",
    )
    p_prop.set_defaults(func=cmd_propose)

    p_deb = sub.add_parser(
        "debate", help="Rounds 1..K: bounded cross-critique resuming Grok's research session"
    )
    add_common_args(p_deb)
    add_prompt_args(p_deb)
    p_deb.add_argument("--state", required=True, help="Path to debate JSON state file")
    p_deb.add_argument("--resume", default=None, help="Override session ID to resume")
    p_deb.add_argument("--max-turns", type=int, default=DEFAULT_RESEARCH_MAX_TURNS)
    p_deb.add_argument("--timeout", type=int, default=DEFAULT_RESEARCH_TIMEOUT)
    p_deb.add_argument(
        "--allow-fetch",
        action="store_true",
        help="Allow direct URL Fetch tool in read-only mode (disabled by default via --disallowed-tools Fetch)",
    )
    p_deb.add_argument(
        "--allow-subagents",
        action="store_true",
        help="Allow Grok to spawn nested subagents during debate (disabled by default via --no-subagents)",
    )
    p_deb.add_argument(
        "--override-converged",
        action="store_true",
        help="Allow one more round if state was marked converged (still respects max_debate_rounds)",
    )
    p_deb.set_defaults(func=cmd_debate)

    p_exec = sub.add_parser(
        "exec", help="Execution/implementation (or targeted revision) via Grok"
    )
    add_common_args(p_exec)
    add_prompt_args(p_exec)
    p_exec.add_argument("--state", default=None, help="Optional JSON state file for tracking")
    p_exec.add_argument("--topic", default=None, help="Short label when creating a new state file")
    p_exec.add_argument("--resume", default=None, help="Resume an existing Grok execution session")
    p_exec.add_argument(
        "--revision",
        action="store_true",
        help="Mark this call as a post-review revision (increments bounded review_round)",
    )
    p_exec.add_argument(
        "--max-review-rounds",
        type=int,
        default=None,
        help=f"Max post-review revision loops (default: inherit from state or {DEFAULT_MAX_REVIEW_ROUNDS}, max: {HARD_MAX_REVIEW_ROUNDS})",
    )
    p_exec.add_argument("--max-turns", type=int, default=DEFAULT_EXEC_MAX_TURNS)
    p_exec.add_argument("--timeout", type=int, default=DEFAULT_EXEC_TIMEOUT)
    p_exec.add_argument(
        "--deny",
        action="append",
        default=[],
        help="Additional Grok permission deny rules (repeatable)",
    )
    p_exec.add_argument(
        "--no-default-denies",
        action="store_true",
        help="Disable built-in safety deny rules (use with extreme care)",
    )
    p_exec.add_argument(
        "--worktree",
        default=None,
        help="Run Grok execution inside an isolated git worktree of this name",
    )
    p_exec.add_argument(
        "--worktree-ref",
        default=None,
        help="Base git ref for --worktree",
    )
    p_exec.set_defaults(func=cmd_exec)

    p_stat = sub.add_parser("status", help="Inspect state file progress, sessions, and token usage")
    p_stat.add_argument("--state", required=True, help="Path to JSON state file")
    p_stat.set_defaults(func=cmd_status)

    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
