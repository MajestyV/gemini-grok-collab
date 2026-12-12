#!/usr/bin/env python3
"""
Cross-platform Bridge CLI (v2) for Antigravity (Gemini) <-> Cursor/Grok CLI collaboration.

Supported hosts (zero external dependencies, Python 3.10+ stdlib only):
- Native Windows (python + grok.exe / cursor-agent.exe)
- Native macOS (python3 + grok / cursor-agent)
- Native Linux / Ubuntu (python3 + grok / cursor-agent)
- WSL2 Ubuntu invoking either native Linux `grok` or Windows `grok.exe` (automatic
  wslpath/WSLENV translation and UNC-to-POSIX path normalization).

Capabilities:
- Streaming NDJSON runner (`Popen` + daemon reader threads + `stdin=DEVNULL`) with
  real-time `.trace.jsonl` capture, instant `session_id` extraction, hard timeout
  (`124`), and stall watchdog (`125`).
- Unified `record_attempt()` state persistence (Schema v2, backward-compatible with v1)
  on EVERY outcome (success, non-zero exit, `max_turn_requests`, stall, or timeout).
- Verified read-only tool allowlists (`--tools Read,Glob,Grep[,WebSearch]`) for
  `propose`, `debate`, and `review`, plus expanded `Bash`/`Shell`/`Execute` denies and
  optional `--no-shell` write-only mode for `exec`.
- Multi-repo `--add-dir` persistence, Mode C `--fork-session`, reverse code `review`,
  CRLF detection, and Linux/native `--accept-cmd` post-exec checks.
"""

from __future__ import annotations

import argparse
import datetime as dt
import glob
import json
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

BRIDGE_VERSION = "2.0.0"
STATE_SCHEMA_VERSION = 2

DEFAULT_MODEL = os.environ.get("GROK_COLLAB_MODEL", "grok-4.7")
DEFAULT_RESEARCH_EFFORT = os.environ.get("GROK_COLLAB_EFFORT", "high")
DEFAULT_EXEC_EFFORT = os.environ.get("GROK_COLLAB_EXEC_EFFORT", "medium")
DEFAULT_ENV_FILE = os.environ.get(
    "GROK_COLLAB_ENV_FILE",
    os.path.expanduser("~/.grok/cursor_api_key.env"),
)

DEFAULT_MAX_DEBATE_ROUNDS = 2
HARD_MAX_DEBATE_ROUNDS = 3
DEFAULT_MAX_REVIEW_ROUNDS = 2
HARD_MAX_REVIEW_ROUNDS = 3
MAX_TURN_RESUME_CAP = 1

DEFAULT_RESEARCH_MAX_TURNS = 10
DEFAULT_EXEC_MAX_TURNS = 12
DEFAULT_REVIEW_MAX_TURNS = 8
DEFAULT_RESEARCH_TIMEOUT = 600
DEFAULT_EXEC_TIMEOUT = 600
DEFAULT_REVIEW_TIMEOUT = 360
DEFAULT_STALL_TIMEOUT = 240
DEFAULT_ACCEPT_TIMEOUT = 120

READONLY_DENY_RULES = [
    "Shell(*)",
    "Bash(*)",
]

DEFAULT_EXEC_DENY_RULES = [
    "Bash(rm -rf *)",
    "Bash(git push*)",
    "Bash(git reset --hard*)",
    "Bash(sudo *)",
    "Shell(rm -rf *)",
    "Shell(git push*)",
    "Shell(git reset --hard*)",
    "Shell(sudo *)",
]

VERDICT_RE = re.compile(
    r"(?im)^\s*(?:\*{0,2})VERDICT(?:\*{0,2})\s*[:：]\s*(?:\*{0,2})(CONVERGED|OPEN_DISAGREEMENT)(?:\*{0,2})\b"
)
_WSL_UNC_RE = re.compile(r"^//(?:\?/UNC/)?wsl(?:\.localhost|\$)/[^/]+/(.+)$", re.IGNORECASE)
_WSL_MNT_RE = re.compile(r"^/mnt/([a-zA-Z])(?:/(.*))?$")
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")


# ---------------------------------------------------------------------------
# Platform & path utilities (Windows / macOS / Linux / WSL2)
# ---------------------------------------------------------------------------


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def is_windows() -> bool:
    return os.name == "nt"


def is_macos() -> bool:
    return sys.platform == "darwin"


def is_wsl() -> bool:
    if os.name != "posix":
        return False
    if os.environ.get("WSL_DISTRO_NAME") or os.environ.get("WSL_INTEROP"):
        return True
    try:
        return "microsoft" in Path("/proc/version").read_text(encoding="utf-8", errors="ignore").lower()
    except OSError:
        return False


def is_wsl_windows_exe(grok_bin: str | None) -> bool:
    return bool(grok_bin and is_wsl() and grok_bin.lower().endswith(".exe"))


def _is_executable_file(path: str) -> bool:
    if not path or not os.path.isfile(path):
        return False
    if is_windows():
        return True
    return os.access(path, os.X_OK)


def to_cli_path(path: str, grok_bin: str) -> str:
    """Translate a local path for the target CLI binary (no-op unless WSL -> .exe)."""
    if not is_wsl_windows_exe(grok_bin):
        return path
    try:
        proc = subprocess.run(
            ["wslpath", "-w", path],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    except Exception:
        pass
    mnt_match = _WSL_MNT_RE.match(path)
    if mnt_match:
        drive = mnt_match.group(1).upper()
        rest = (mnt_match.group(2) or "").replace("/", "\\")
        return f"{drive}:\\{rest}" if rest else f"{drive}:\\"
    distro = os.environ.get("WSL_DISTRO_NAME", "Ubuntu")
    if path.startswith("/"):
        return f"\\\\wsl.localhost\\{distro}" + path.replace("/", "\\")
    return path


def to_local_path(reported: str | None, fallback: str) -> str:
    """Normalize a CLI-reported path (including Windows UNC) back to a host-local path."""
    if not reported:
        return fallback
    if is_windows():
        return os.path.realpath(reported) if os.path.isdir(reported) else fallback

    as_posix = reported.replace("\\", "/")
    match = _WSL_UNC_RE.match(as_posix)
    if match:
        candidate = "/" + match.group(1).lstrip("/")
        if os.path.isdir(candidate):
            return os.path.realpath(candidate)
        return candidate

    if is_wsl() and _WIN_DRIVE_RE.match(reported):
        try:
            proc = subprocess.run(
                ["wslpath", "-u", reported],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                cand = proc.stdout.strip()
                if os.path.isdir(cand):
                    return os.path.realpath(cand)
                return cand
        except Exception:
            pass

    if os.path.isdir(reported):
        return os.path.realpath(reported)
    return fallback


def emit_json(payload: dict[str, Any], exit_code: int = 0) -> None:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    sys.exit(exit_code)


def _detect_wsl_windows_user() -> str | None:
    for cmd in (["cmd.exe", "/c", "echo", "%USERNAME%"], ["whoami.exe"]):
        try:
            proc = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=2,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                raw = proc.stdout.strip().splitlines()[-1].strip()
                if "\\" in raw:
                    raw = raw.rsplit("\\", 1)[-1]
                if raw and raw != "%USERNAME%":
                    return raw
        except Exception:
            continue
    return None


def resolve_grok_bin(explicit: str | None = None) -> str:
    candidates: list[str | None] = [
        explicit,
        os.environ.get("GROK_CLI_BIN"),
        shutil.which("grok"),
        shutil.which("cursor-agent"),
    ]
    if is_windows() or is_wsl():
        candidates.extend([shutil.which("grok.exe"), shutil.which("cursor-agent.exe")])

    home_bins = (
        [
            os.path.expanduser("~/.grok/bin/grok.exe"),
            os.path.expanduser("~/.grok/bin/grok"),
            os.path.expanduser("~/.local/bin/grok.exe"),
            os.path.expanduser("~/.local/bin/grok"),
        ]
        if is_windows()
        else [
            os.path.expanduser("~/.grok/bin/grok"),
            os.path.expanduser("~/.local/bin/grok"),
            os.path.expanduser("~/.grok/bin/grok.exe"),
            os.path.expanduser("~/.local/bin/grok.exe"),
        ]
    )
    candidates.extend(home_bins)

    if is_macos():
        candidates.extend(
            [
                "/opt/homebrew/bin/grok",
                "/usr/local/bin/grok",
                "/opt/homebrew/bin/cursor-agent",
                "/usr/local/bin/cursor-agent",
            ]
        )

    if is_wsl():
        win_user = _detect_wsl_windows_user()
        if win_user:
            candidates.extend(
                [
                    f"/mnt/c/Users/{win_user}/.grok/bin/grok.exe",
                    f"/mnt/c/Users/{win_user}/.local/bin/grok.exe",
                ]
            )
        for pattern in (
            "/mnt/c/Users/*/.grok/bin/grok.exe",
            "/mnt/c/Users/*/.local/bin/grok.exe",
        ):
            candidates.extend(sorted(glob.glob(pattern)))

    for candidate in candidates:
        if candidate and _is_executable_file(candidate):
            return candidate

    emit_json(
        {
            "ok": False,
            "error": (
                "Grok/Cursor CLI binary not found. Expected `grok` or `cursor-agent` in PATH "
                "(or set GROK_CLI_BIN / --bin)."
            ),
        },
        exit_code=2,
    )
    raise AssertionError("unreachable")


def load_env_with_auth(
    env_file: str, grok_bin: str | None = None
) -> tuple[dict[str, str], str]:
    env = os.environ.copy()
    env["GROK_DISABLE_AUTOUPDATER"] = "1"
    auth_source = "none"

    if env.get("CURSOR_API_KEY"):
        auth_source = "env:CURSOR_API_KEY"
    if auth_source == "none" and env_file and os.path.isfile(env_file):
        try:
            loaded_keys: set[str] = set()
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
                        loaded_keys.add(key)
            if "CURSOR_API_KEY" in loaded_keys:
                auth_source = f"file:{env_file}"
            elif "XAI_API_KEY" in loaded_keys:
                auth_source = f"file:{env_file}(XAI_API_KEY)"
        except OSError as exc:
            emit_json(
                {
                    "ok": False,
                    "error": f"Failed to read credentials file {env_file}: {exc}",
                },
                exit_code=2,
            )
    if auth_source == "none" and env.get("XAI_API_KEY"):
        auth_source = "env:XAI_API_KEY"
    if auth_source == "none" and os.path.isfile(os.path.expanduser("~/.grok/auth.json")):
        auth_source = "file:~/.grok/auth.json"
    if auth_source == "none" and grok_bin and is_wsl_windows_exe(grok_bin):
        win_auth = Path(grok_bin).resolve().parents[1] / "auth.json"
        if win_auth.is_file():
            auth_source = f"file:{win_auth}"

    if is_wsl_windows_exe(grok_bin):
        existing = [seg for seg in env.get("WSLENV", "").split(":") if seg]
        existing_keys = {seg.split("/", 1)[0] for seg in existing}
        for key in ("CURSOR_API_KEY", "XAI_API_KEY", "GROK_DISABLE_AUTOUPDATER"):
            if key in env and key not in existing_keys:
                existing.append(key)
        if existing:
            env["WSLENV"] = ":".join(existing)

    return env, auth_source


def probe_cli_capabilities(grok_bin: str, env: dict[str, str]) -> dict[str, Any]:
    """Run a fast stdin-closed `--help` probe to detect real supported CLI flags."""
    defaults: dict[str, Any] = {
        "probe_ok": False,
        "stream_format": "stream-json",
        "supports_stream_json": True,
        "supports_tools": True,
        "supports_disallowed_tools": True,
        "supports_add_dir": True,
        "supports_fork_session": True,
        "supports_debug_file": True,
        "supports_rules": True,
        "supports_json_schema": True,
        "supports_no_plan": True,
        "supports_no_subagents": True,
    }
    try:
        proc = subprocess.run(
            [grok_bin, "--help"],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8,
        )
        text = (proc.stdout or "") + "\n" + (proc.stderr or "")
        if proc.returncode != 0 or not text.strip():
            return defaults
        stream_fmt = None
        for cand in ("stream-json", "streaming-json"):
            if cand in text:
                stream_fmt = cand
                break
        return {
            "probe_ok": True,
            "stream_format": stream_fmt or "json",
            "supports_stream_json": stream_fmt is not None,
            "supports_tools": "--tools" in text,
            "supports_disallowed_tools": "--disallowed-tools" in text,
            "supports_add_dir": "--add-dir" in text,
            "supports_fork_session": "--fork-session" in text,
            "supports_debug_file": "--debug-file" in text,
            "supports_rules": "--rules" in text,
            "supports_json_schema": "--json-schema" in text,
            "supports_no_plan": "--no-plan" in text,
            "supports_no_subagents": "--no-subagents" in text,
        }
    except Exception:
        return defaults


# ---------------------------------------------------------------------------
# State, prompt, git, CRLF, and post-exec acceptance utilities
# ---------------------------------------------------------------------------


def read_prompt_text(prompt: str | None, prompt_file: str | None, allow_empty: bool = False) -> str:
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

    if not text and not allow_empty:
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
        data = json.loads(state_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("State JSON root must be an object.")
        return data
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        emit_json(
            {"ok": False, "error": f"Failed to parse state file {state_path}: {exc}"},
            exit_code=2,
        )
        raise AssertionError("unreachable")


def save_state(state_path: Path, state: dict[str, Any]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = state_path.with_suffix(state_path.suffix + ".tmp")
    tmp_path.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    os.replace(tmp_path, state_path)


def default_sidecar_path(state_path: Path | None, suffix: str) -> str | None:
    if state_path is None:
        return None
    return str(state_path.with_name(f"{state_path.stem}{suffix}"))


def git_changed_files(cwd: str) -> tuple[list[str], str | None]:
    """Return `(changed_lines, error_or_None)` running `git status --short` locally."""
    try:
        proc = subprocess.run(
            ["git", "status", "--short"],
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or f"git exited with {proc.returncode}").strip()
            return [], err[:300]
        return [line for line in proc.stdout.splitlines() if line.strip()], None
    except Exception as exc:
        return [], str(exc)[:300]


def git_working_diff(cwd: str, max_chars: int = 80000) -> tuple[str, str | None]:
    """Collect unstaged + staged git diff for `review --git-diff`."""
    try:
        parts: list[str] = []
        for args in (["git", "diff", "--cached"], ["git", "diff"]):
            proc = subprocess.run(
                args,
                cwd=cwd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
            )
            if proc.returncode != 0:
                err = (proc.stderr or f"git diff exited {proc.returncode}").strip()
                return "", err[:300]
            if proc.stdout.strip():
                parts.append(proc.stdout)
        combined = "\n".join(parts).strip()
        if len(combined) > max_chars:
            combined = combined[:max_chars] + f"\n\n... [diff truncated at {max_chars} chars] ...\n"
        return combined, None
    except Exception as exc:
        return "", str(exc)[:300]


def scan_crlf_files(cwd: str, status_lines: list[str], max_bytes: int = 2_000_000) -> list[str]:
    """Return relative paths of changed text files containing CRLF (`\\r\\n`)."""
    crlf: list[str] = []
    root = Path(cwd)
    for line in status_lines:
        if len(line) < 4:
            continue
        code = line[:2]
        if "D" in code:
            continue
        rel = line[3:].strip()
        if " -> " in rel:
            rel = rel.split(" -> ", 1)[1].strip()
        rel = rel.strip('"')
        full = root / rel
        if not full.is_file():
            continue
        try:
            if full.stat().st_size > max_bytes:
                continue
            raw = full.read_bytes()
            if b"\x00" in raw[:8192]:
                continue
            if b"\r\n" in raw:
                crlf.append(rel)
        except OSError:
            continue
    return sorted(set(crlf))


def run_accept_commands(
    commands: list[str], cwd: str, timeout_secs: int = DEFAULT_ACCEPT_TIMEOUT
) -> list[dict[str, Any]]:
    """Run user-specified acceptance commands locally in `cwd` with stdin closed."""
    results: list[dict[str, Any]] = []
    for cmd_str in commands:
        t0 = time.monotonic()
        try:
            proc = subprocess.run(
                cmd_str,
                shell=True,
                cwd=cwd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_secs,
            )
            dur_ms = int((time.monotonic() - t0) * 1000)
            results.append(
                {
                    "cmd": cmd_str,
                    "ok": proc.returncode == 0,
                    "exit_code": proc.returncode,
                    "duration_ms": dur_ms,
                    "stdout_tail": (proc.stdout or "")[-2000:],
                    "stderr_tail": (proc.stderr or "")[-1000:],
                }
            )
        except subprocess.TimeoutExpired:
            dur_ms = int((time.monotonic() - t0) * 1000)
            results.append(
                {
                    "cmd": cmd_str,
                    "ok": False,
                    "exit_code": 124,
                    "duration_ms": dur_ms,
                    "stdout_tail": "",
                    "stderr_tail": f"Acceptance command timed out after {timeout_secs}s.",
                }
            )
        except Exception as exc:
            dur_ms = int((time.monotonic() - t0) * 1000)
            results.append(
                {
                    "cmd": cmd_str,
                    "ok": False,
                    "exit_code": 1,
                    "duration_ms": dur_ms,
                    "stdout_tail": "",
                    "stderr_tail": str(exc)[:500],
                }
            )
    return results


def detect_verdict(text: str) -> str:
    matches = list(VERDICT_RE.finditer(text))
    if not matches:
        return "UNSPECIFIED"
    return matches[-1].group(1).upper()


def merge_add_dirs(cli_dirs: list[str] | None, state_dirs: list[str] | None) -> list[str]:
    merged: list[str] = []
    for raw in list(state_dirs or []) + list(cli_dirs or []):
        if not raw:
            continue
        norm = os.path.realpath(raw)
        if norm not in merged:
            merged.append(norm)
    return merged


# ---------------------------------------------------------------------------
# Cross-platform streaming process runner
# ---------------------------------------------------------------------------


def terminate_process_tree(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is not None:
        return
    if is_windows():
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=5,
            )
        except Exception:
            pass
        try:
            proc.kill()
        except Exception:
            pass
        return

    try:
        pgid = os.getpgid(proc.pid)
        os.killpg(pgid, signal.SIGTERM)
        try:
            proc.wait(timeout=2)
            return
        except subprocess.TimeoutExpired:
            os.killpg(pgid, signal.SIGKILL)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _extract_assistant_text(event: dict[str, Any]) -> str:
    msg = event.get("message")
    if not isinstance(msg, dict):
        return ""
    content = msg.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        chunks = [
            c.get("text", "")
            for c in content
            if isinstance(c, dict) and c.get("type") == "text" and isinstance(c.get("text"), str)
        ]
        return "".join(chunks).strip()
    return ""


def _extract_tool_name(event: dict[str, Any]) -> str | None:
    tc = event.get("tool_call")
    if isinstance(tc, dict) and tc:
        fn = tc.get("function")
        if isinstance(fn, dict) and fn.get("name"):
            return f"function:{fn['name']}"
        for k in tc.keys():
            if k not in ("startedAtMs", "completedAtMs", "id", "callId"):
                return str(k)
        return ",".join(str(k) for k in tc.keys())
    name = event.get("tool") or event.get("name")
    return str(name) if name else None


def _parse_single_json_fallback(stdout_str: str) -> dict[str, Any] | None:
    if not stdout_str:
        return None
    try:
        obj = json.loads(stdout_str)
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        lines = [ln for ln in stdout_str.splitlines() if ln.strip()]
        for idx in range(len(lines) - 1, -1, -1):
            if lines[idx].lstrip().startswith("{"):
                try:
                    obj = json.loads("\n".join(lines[idx:]))
                    if isinstance(obj, dict):
                        return obj
                except json.JSONDecodeError:
                    continue
    return None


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
    stall_timeout_secs: int = DEFAULT_STALL_TIMEOUT,
    resume_session_id: str | None = None,
    fork_session: bool = False,
    no_web: bool = False,
    allow_fetch: bool = False,
    allow_subagents: bool = False,
    allow_plan: bool = False,
    no_shell: bool = False,
    with_memory: bool = False,
    deny_rules: list[str] | None = None,
    add_dirs: list[str] | None = None,
    worktree: str | None = None,
    worktree_ref: str | None = None,
    rules_text: str | None = None,
    json_schema: str | None = None,
    trace_file: str | None = None,
    debug_file: str | None = None,
    legacy_json: bool = False,
) -> dict[str, Any]:
    tmp_fd, tmp_prompt_path = tempfile.mkstemp(prefix="grok_collab_", suffix=".md")
    trace_fh = None
    try:
        with os.fdopen(tmp_fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(prompt_text)

        cli_prompt_path = to_cli_path(tmp_prompt_path, grok_bin)
        cli_cwd = to_cli_path(cwd, grok_bin)
        out_format = "json" if legacy_json else "stream-json"

        cmd: list[str] = [
            grok_bin,
            "--prompt-file",
            cli_prompt_path,
            "--cwd",
            cli_cwd,
            "-m",
            model,
            "--reasoning-effort",
            effort,
            "--output-format",
            out_format,
            "--no-auto-update",
            "--max-turns",
            str(max_turns),
        ]

        if not with_memory:
            cmd.append("--no-memory")

        if resume_session_id:
            cmd.extend(["-r", resume_session_id])
            if fork_session:
                cmd.append("--fork-session")

        for extra_dir in add_dirs or []:
            cmd.extend(["--add-dir", to_cli_path(extra_dir, grok_bin)])

        if debug_file:
            Path(debug_file).parent.mkdir(parents=True, exist_ok=True)
            cmd.extend(["--debug-file", to_cli_path(debug_file, grok_bin)])

        if rules_text:
            cmd.extend(["--rules", rules_text])

        if json_schema:
            cmd.extend(["--json-schema", json_schema])

        if mode in ("propose", "debate", "review"):
            cmd.extend(["--permission-mode", "dontAsk", "--no-plan"])
            if not allow_subagents:
                cmd.append("--no-subagents")
            if no_web:
                cmd.append("--disable-web-search")
                cmd.extend(["--tools", "Read,Glob,Grep"])
            elif allow_fetch:
                cmd.extend(["--tools", "Read,Glob,Grep,WebSearch"])
                cmd.extend(["--allow", "Fetch"])
            else:
                cmd.extend(["--tools", "Read,Glob,Grep,WebSearch"])
            for rule in READONLY_DENY_RULES:
                cmd.extend(["--deny", rule])
        elif mode == "exec":
            cmd.append("--always-approve")
            if not allow_plan:
                cmd.append("--no-plan")
            if not allow_subagents:
                cmd.append("--no-subagents")
            if no_shell:
                cmd.extend(["--disallowed-tools", "Shell,Execute"])
                for rule in READONLY_DENY_RULES:
                    cmd.extend(["--deny", rule])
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

        if trace_file:
            Path(trace_file).parent.mkdir(parents=True, exist_ok=True)
            trace_fh = open(trace_file, "a", encoding="utf-8", newline="\n")

        popen_kwargs: dict[str, Any] = {
            "env": env,
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
        }
        if is_windows():
            popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        else:
            popen_kwargs["start_new_session"] = True

        t0 = time.monotonic()
        proc = subprocess.Popen(cmd, **popen_kwargs)

        out_q: queue.Queue[str | None] = queue.Queue()
        stderr_chunks: list[str] = []

        def _pump_stdout() -> None:
            assert proc.stdout is not None
            try:
                for line in proc.stdout:
                    out_q.put(line)
            finally:
                out_q.put(None)

        def _pump_stderr() -> None:
            assert proc.stderr is not None
            total = 0
            for chunk in iter(lambda: proc.stderr.read(4096), ""):
                if total < 64_000:
                    stderr_chunks.append(chunk)
                    total += len(chunk)

        t_out = threading.Thread(target=_pump_stdout, daemon=True)
        t_err = threading.Thread(target=_pump_stderr, daemon=True)
        t_out.start()
        t_err.start()

        raw_stdout_lines: list[str] = []
        session_id: str | None = resume_session_id
        request_id: str | None = None
        api_key_source: str | None = None
        reported_cwd: str | None = None
        last_tool: str | None = None
        tool_calls_count = 0
        assistant_turns = 0
        last_assistant_text = ""
        thought_chunks: list[str] = []
        result_event: dict[str, Any] | None = None
        error_event: dict[str, Any] | None = None

        hard_deadline = t0 + max(1, int(timeout_secs))
        last_activity = t0
        timed_out_reason: str | None = None
        eof_reached = False

        while not eof_reached:
            now = time.monotonic()
            if now >= hard_deadline:
                timed_out_reason = "timeout"
                break
            if stall_timeout_secs > 0 and (now - last_activity) >= stall_timeout_secs:
                timed_out_reason = "stall_timeout"
                break

            wait_slice = min(0.5, max(0.05, hard_deadline - now))
            if stall_timeout_secs > 0:
                wait_slice = min(wait_slice, max(0.05, stall_timeout_secs - (now - last_activity)))

            try:
                item = out_q.get(timeout=wait_slice)
            except queue.Empty:
                if proc.poll() is not None and not t_out.is_alive():
                    break
                continue

            if item is None:
                eof_reached = True
                break

            last_activity = time.monotonic()
            raw_stdout_lines.append(item)
            if trace_fh is not None:
                trace_fh.write(item)
                trace_fh.flush()

            stripped = item.strip()
            if not stripped or not stripped.startswith("{"):
                continue
            try:
                ev = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if not isinstance(ev, dict):
                continue

            ev_sid = ev.get("session_id") or ev.get("sessionId")
            if ev_sid:
                session_id = str(ev_sid)
            ev_rid = ev.get("request_id") or ev.get("requestId")
            if ev_rid:
                request_id = str(ev_rid)
            if ev.get("cwd") and isinstance(ev.get("cwd"), str):
                reported_cwd = ev["cwd"]

            ev_type = ev.get("type")
            if ev_type == "system" and ev.get("subtype") == "init":
                if ev.get("apiKeySource"):
                    api_key_source = str(ev["apiKeySource"])
            elif ev_type == "thinking":
                delta = ev.get("text")
                if isinstance(delta, str) and sum(len(x) for x in thought_chunks) < 1200:
                    thought_chunks.append(delta)
            elif ev_type == "tool_call":
                if ev.get("subtype") == "started":
                    tool_calls_count += 1
                    tname = _extract_tool_name(ev)
                    if tname:
                        last_tool = tname
            elif ev_type == "assistant":
                assistant_turns += 1
                txt = _extract_assistant_text(ev)
                if txt:
                    last_assistant_text = txt
            elif ev_type == "result":
                result_event = ev
            elif ev_type == "error":
                error_event = ev

        if timed_out_reason is not None:
            terminate_process_tree(proc)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            t_err.join(timeout=1.0)
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            stderr_str = "".join(stderr_chunks).strip()
            is_stall = timed_out_reason == "stall_timeout"
            return {
                "ok": False,
                "error": (
                    f"Grok CLI stalled with no stream events for {stall_timeout_secs}s "
                    f"(last_tool={last_tool or 'none'}, elapsed={elapsed_ms // 1000}s)."
                    if is_stall
                    else f"Grok CLI timed out after {timeout_secs}s "
                    f"(last_tool={last_tool or 'none'}, turns_observed={assistant_turns})."
                ),
                "exit_code": 125 if is_stall else 124,
                "stop_reason": timed_out_reason,
                "session_id": session_id,
                "request_id": request_id,
                "api_key_source": api_key_source,
                "grok_reported_cwd": reported_cwd,
                "cwd": to_local_path(reported_cwd, cwd),
                "num_turns": assistant_turns or None,
                "tool_calls_count": tool_calls_count,
                "last_tool": last_tool,
                "duration_ms": elapsed_ms,
                "partial": True,
                "partial_text": last_assistant_text or None,
                "trace_file": trace_file,
                "debug_file": debug_file,
                "stderr": stderr_str[:2000],
            }

        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            terminate_process_tree(proc)
        t_out.join(timeout=2.0)
        t_err.join(timeout=2.0)

        elapsed_ms = int((time.monotonic() - t0) * 1000)
        stdout_str = "".join(raw_stdout_lines).strip()
        stderr_str = "".join(stderr_chunks).strip()

        parsed: dict[str, Any] | None = result_event or error_event
        if parsed is None:
            parsed = _parse_single_json_fallback(stdout_str)
            if parsed:
                if parsed.get("sessionId") or parsed.get("session_id"):
                    session_id = str(parsed.get("sessionId") or parsed.get("session_id"))
                if parsed.get("requestId") or parsed.get("request_id"):
                    request_id = str(parsed.get("requestId") or parsed.get("request_id"))
                if parsed.get("cwd"):
                    reported_cwd = str(parsed["cwd"])

        local_eff_cwd = to_local_path(reported_cwd, cwd)
        final_result = (
            (parsed or {}).get("result")
            or (parsed or {}).get("text")
            or last_assistant_text
            or ""
        )
        stop_reason = (parsed or {}).get("stopReason") or (parsed or {}).get("stop_reason")
        num_turns = (parsed or {}).get("num_turns") or (assistant_turns or None)
        usage = (parsed or {}).get("usage")
        duration_ms = (parsed or {}).get("duration_ms") or elapsed_ms
        models_used = list(((parsed or {}).get("modelUsage") or {}).keys())
        thought_excerpt = ((parsed or {}).get("thought") or "".join(thought_chunks))[:1000]

        is_cli_error = (
            proc.returncode != 0
            or parsed is None
            or parsed.get("type") == "error"
            or parsed.get("is_error") is True
            or stop_reason == "max_turn_requests"
        )

        if is_cli_error:
            err_msg = (
                (parsed or {}).get("message")
                or (parsed or {}).get("error")
                or (parsed or {}).get("subtype")
                or stderr_str
                or (stdout_str[:1000] if parsed is None else "")
                or f"Grok CLI exited with code {proc.returncode}"
            )
            if proc.returncode == 0 and parsed is None:
                err_msg = "Grok CLI succeeded but returned non-JSON stdout."
            return {
                "ok": False,
                "error": str(err_msg),
                "exit_code": proc.returncode if proc.returncode != 0 else 1,
                "stop_reason": stop_reason,
                "session_id": session_id,
                "request_id": request_id,
                "api_key_source": api_key_source,
                "grok_reported_cwd": reported_cwd,
                "cwd": local_eff_cwd,
                "num_turns": num_turns,
                "tool_calls_count": tool_calls_count,
                "last_tool": last_tool,
                "duration_ms": duration_ms,
                "usage": usage,
                "result": final_result,
                "partial": bool(final_result),
                "partial_text": final_result or None,
                "trace_file": trace_file,
                "debug_file": debug_file,
                "stderr": stderr_str[:2000],
            }

        return {
            "ok": True,
            "session_id": session_id,
            "request_id": request_id,
            "api_key_source": api_key_source,
            "grok_reported_cwd": reported_cwd,
            "cwd": local_eff_cwd,
            "stop_reason": stop_reason,
            "num_turns": num_turns,
            "tool_calls_count": tool_calls_count,
            "last_tool": last_tool,
            "duration_ms": duration_ms,
            "models_used": models_used,
            "usage": usage,
            "result": final_result,
            "thought_excerpt": thought_excerpt,
            "trace_file": trace_file,
            "debug_file": debug_file,
            "stderr": stderr_str[:2000],
        }
    finally:
        if trace_fh is not None:
            try:
                trace_fh.close()
            except OSError:
                pass
        if os.path.exists(tmp_prompt_path):
            try:
                os.unlink(tmp_prompt_path)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Prompt builders
# ---------------------------------------------------------------------------


def _readonly_tool_prefix(no_web: bool, allow_fetch: bool) -> str:
    if no_web:
        return (
            "Tool policy (strict read-only): Use ONLY Read, Glob, and Grep inside the "
            "allowed workspace directories. Do NOT call Shell, Execute, bash, PowerShell, or wsl.\n\n"
        )
    if allow_fetch:
        return (
            "Tool policy (read-only): Use Read, Glob, Grep, and concise web lookups "
            "(at most 4–6 targeted queries). Do NOT call Shell, Execute, bash, PowerShell, or wsl.\n\n"
        )
    return (
        "Tool policy (strict read-only): Use ONLY Read, Glob, Grep, and WebSearch "
        "(budget at most 4–6 targeted queries). Do NOT call Shell, Execute, bash, PowerShell, or wsl.\n\n"
    )


def build_propose_prompt(
    user_prompt: str, raw: bool, no_web: bool = False, allow_fetch: bool = False
) -> str:
    guard = _readonly_tool_prefix(no_web=no_web, allow_fetch=allow_fetch)
    if raw:
        return guard + user_prompt
    return (
        "You are participating in a multi-agent technical research collaboration with Gemini "
        "(you are Grok, operating in READ-ONLY research mode — do not attempt to modify files).\n"
        "This is Round 0 (Independent Proposal). Formulate your own rigorous, independent "
        "technical route based on the problem and codebase/evidence.\n\n"
        f"{guard}"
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
    guard = _readonly_tool_prefix(no_web=no_web, allow_fetch=allow_fetch)
    if raw:
        return guard + user_prompt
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
        f"{guard}"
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


def build_exec_prompt(
    user_prompt: str,
    raw: bool,
    is_revision: bool,
    wsl_win_exe: bool = False,
    no_shell: bool = False,
) -> str:
    constraints: list[str] = []
    if wsl_win_exe:
        constraints.append(
            "WSL2 cross-OS guard: Write all text files in UTF-8 with Unix LF (\\n) line endings. "
            "Do NOT create POSIX symlinks via Windows tools (leave symlink creation to Gemini)."
        )
    if no_shell:
        constraints.append(
            "Write-only guard: Shell/Execute tools are disabled for this run. Use file read/edit/write "
            "tools only; Gemini will run build/test verification independently."
        )
    prefix = ("\n".join(constraints) + "\n\n") if constraints else ""
    if raw:
        return prefix + user_prompt
    header = (
        "You are executing a targeted REVISION requested after Gemini's independent code review. "
        "Address every review finding cleanly, avoid unrelated refactors, and keep edits surgical."
        if is_revision
        else "You are the implementation/execution agent in a Gemini-planned, Grok-executed, "
        "Gemini-reviewed workflow. Start writing target files promptly (within your first 2–4 turns) "
        "instead of exhaustively re-reading the repository."
    )
    return (
        f"{header}\n\n"
        f"{prefix}"
        "When finished, conclude with a concise Execution Report containing:\n"
        "1. Summary of Changes\n"
        "2. Modified / Created Files (exact paths)\n"
        "3. Verification Commands Run & Observed Outputs (or 'Deferred to Gemini' if shell disabled)\n"
        "4. Known Limitations, Edge Cases, or Follow-ups\n\n"
        "--- ASSIGNMENT ---\n"
        f"{user_prompt}\n"
    )


def build_review_prompt(user_prompt: str, diff_text: str, raw: bool) -> str:
    guard = _readonly_tool_prefix(no_web=True, allow_fetch=False)
    body = user_prompt
    if diff_text:
        body = (body + "\n\n" if body else "") + "--- DIFF TO REVIEW ---\n```diff\n" + diff_text + "\n```\n"
    if raw:
        return guard + body
    return (
        "You are Grok acting as an INDEPENDENT ADVERSARIAL CODE REVIEWER (READ-ONLY mode) "
        "auditing changes implemented by Gemini.\n"
        f"{guard}"
        "Inspect the diff and any referenced files for correctness bugs, edge cases, physical/"
        "numerical/scientific rigor, cross-platform/OS issues, security/safety regressions, and missing tests.\n\n"
        "Structure your review clearly:\n"
        "1. Critical / Must-Fix Findings (exact file:line, root cause, minimal fix)\n"
        "2. Edge Cases, Subtle Risks & Missing Tests\n"
        "3. Verified Strengths\n"
        "4. Final line MUST be exactly one of:\n"
        "   VERDICT: CONVERGED\n"
        "   VERDICT: OPEN_DISAGREEMENT\n\n"
        f"{body}\n"
    )


# ---------------------------------------------------------------------------
# Unified v2 state persistence
# ---------------------------------------------------------------------------


def record_attempt(
    *,
    state_path: Path | None,
    state: dict[str, Any],
    phase: str,
    cwd: str,
    model: str,
    effort: str,
    resp: dict[str, Any],
    topic: str | None = None,
    round_num: int | None = None,
    review_round: int | None = None,
    max_debate_rounds: int | None = None,
    max_review_rounds: int | None = None,
    verdict: str | None = None,
    debate_status: str | None = None,
    add_dirs: list[str] | None = None,
    git_status: list[str] | None = None,
    git_status_error: str | None = None,
    crlf_files: list[str] | None = None,
    bridge_checks: list[dict[str, Any]] | None = None,
    update_research_session: bool = False,
    update_exec_session: bool = False,
) -> dict[str, Any]:
    """Persist EVERY run outcome (success, error, max_turns, stall, timeout) into v2 state."""
    if not state:
        state = {
            "version": STATE_SCHEMA_VERSION,
            "created_at": utc_now(),
            "topic": topic or phase,
            "cwd": cwd,
            "grok_reported_cwd": resp.get("grok_reported_cwd"),
            "model": model,
            "effort": effort,
            "add_dirs": list(add_dirs or []),
            "research_session_id": None,
            "debate_round": 0,
            "max_debate_rounds": max_debate_rounds if max_debate_rounds is not None else DEFAULT_MAX_DEBATE_ROUNDS,
            "debate_status": "proposed",
            "exec_session_id": None,
            "exec_cwd": cwd,
            "review_round": 0,
            "max_review_rounds": max_review_rounds if max_review_rounds is not None else DEFAULT_MAX_REVIEW_ROUNDS,
            "exec_max_turn_resumes": 0,
            "last_failed_session_id": None,
            "last_exit_code": 0,
            "last_stop_reason": None,
            "resume_required": False,
            "trace_file": resp.get("trace_file"),
            "debug_file": resp.get("debug_file"),
            "history": [],
        }

    state["version"] = STATE_SCHEMA_VERSION
    state["updated_at"] = utc_now()
    state["cwd"] = cwd
    if resp.get("grok_reported_cwd"):
        state["grok_reported_cwd"] = resp["grok_reported_cwd"]
    state["model"] = model
    if phase in ("propose", "debate", "review"):
        state["research_effort"] = effort
    elif phase in ("exec", "exec_revision"):
        state["exec_effort"] = effort
    if add_dirs is not None:
        state["add_dirs"] = list(add_dirs)
    if resp.get("trace_file"):
        state["trace_file"] = resp["trace_file"]
    if resp.get("debug_file"):
        state["debug_file"] = resp["debug_file"]

    ok = bool(resp.get("ok"))
    exit_code = 0 if ok else int(resp.get("exit_code") or 1)
    stop_reason = resp.get("stop_reason")
    sid = resp.get("session_id")

    state["last_exit_code"] = exit_code
    state["last_stop_reason"] = stop_reason
    state["resume_required"] = bool(
        not ok and sid and stop_reason in ("max_turn_requests", "timeout", "stall_timeout")
    )
    if not ok and sid:
        state["last_failed_session_id"] = sid
    elif ok:
        state["last_failed_session_id"] = None

    if update_research_session and sid:
        state["research_session_id"] = sid
    if update_exec_session and sid:
        state["exec_session_id"] = sid
        state["exec_cwd"] = cwd

    if max_debate_rounds is not None:
        state["max_debate_rounds"] = max_debate_rounds
    if max_review_rounds is not None:
        state["max_review_rounds"] = max_review_rounds
    if ok and round_num is not None:
        state["debate_round"] = round_num
    if ok and debate_status is not None:
        state["debate_status"] = debate_status
    if ok and review_round is not None:
        state["review_round"] = review_round

    if phase in ("exec", "exec_revision"):
        if not ok and stop_reason in ("max_turn_requests", "timeout", "stall_timeout"):
            state["exec_interrupted_resumes"] = int(state.get("exec_interrupted_resumes", 0)) + 1
            if stop_reason == "max_turn_requests":
                state["exec_max_turn_resumes"] = int(state.get("exec_max_turn_resumes", 0)) + 1
        elif ok:
            state["exec_interrupted_resumes"] = 0
            state["exec_max_turn_resumes"] = 0

    entry: dict[str, Any] = {
        "phase": phase,
        "ok": ok,
        "exit_code": exit_code,
        "timestamp": utc_now(),
        "model": model,
        "effort": effort,
        "session_id": sid,
        "request_id": resp.get("request_id"),
        "stop_reason": stop_reason,
        "num_turns": resp.get("num_turns"),
        "tool_calls_count": resp.get("tool_calls_count"),
        "last_tool": resp.get("last_tool"),
        "duration_ms": resp.get("duration_ms"),
        "usage": resp.get("usage"),
        "partial": bool(resp.get("partial", False)),
    }
    if round_num is not None:
        entry["round"] = round_num
    if review_round is not None:
        entry["review_round"] = review_round
    if verdict is not None:
        entry["verdict"] = verdict
    if git_status is not None:
        entry["git_status"] = git_status
    if git_status_error is not None:
        entry["git_status_error"] = git_status_error
    if crlf_files is not None:
        entry["crlf_files"] = crlf_files
    if bridge_checks is not None:
        entry["bridge_checks"] = bridge_checks
    if ok:
        entry["result"] = resp.get("result")
    else:
        entry["error"] = resp.get("error")
        if resp.get("partial_text"):
            entry["partial_text"] = str(resp["partial_text"])[:2000]

    state.setdefault("history", []).append(entry)
    if state_path is not None:
        save_state(state_path, state)
    return state


# ---------------------------------------------------------------------------
# Subcommand handlers
# ---------------------------------------------------------------------------


def cmd_check(args: argparse.Namespace) -> None:
    grok_bin = resolve_grok_bin(args.bin)
    env, auth_source = load_env_with_auth(args.env_file, grok_bin=grok_bin)
    model = args.model or DEFAULT_MODEL
    effort = args.effort or DEFAULT_RESEARCH_EFFORT
    caps = probe_cli_capabilities(grok_bin, env)

    result: dict[str, Any] = {
        "ok": auth_source != "none",
        "bridge_version": BRIDGE_VERSION,
        "host_platform": {
            "sys_platform": sys.platform,
            "os_name": os.name,
            "is_wsl": is_wsl(),
            "is_wsl_windows_exe": is_wsl_windows_exe(grok_bin),
        },
        "grok_bin": grok_bin,
        "auth_source": auth_source,
        "default_model": model,
        "default_research_effort": effort,
        "default_exec_effort": DEFAULT_EXEC_EFFORT,
        "cli_capabilities": caps,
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
            effort="low" if args.effort is None else args.effort,
            mode="propose",
            max_turns=2,
            timeout_secs=60,
            stall_timeout_secs=45,
            no_web=True,
            legacy_json=args.legacy_json or not caps.get("supports_stream_json", True),
        )
        result["live_check"] = ping
        result["ok"] = bool(ping.get("ok"))
        emit_json(result, exit_code=0 if result["ok"] else 1)

    emit_json(result, exit_code=0)


def cmd_propose(args: argparse.Namespace) -> None:
    grok_bin = resolve_grok_bin(args.bin)
    env, auth_source = load_env_with_auth(args.env_file, grok_bin=grok_bin)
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
    add_dirs = merge_add_dirs(args.add_dir, None)
    model = args.model or DEFAULT_MODEL
    effort = args.effort or DEFAULT_RESEARCH_EFFORT
    raw_prompt = read_prompt_text(args.prompt, args.prompt_file)
    full_prompt = build_propose_prompt(
        raw_prompt, args.raw_prompt, no_web=args.no_web, allow_fetch=args.allow_fetch
    )

    state_path = Path(args.state) if args.state else None
    trace_file = args.trace_file or default_sidecar_path(state_path, ".trace.jsonl")
    debug_file = (
        None
        if args.no_debug_file
        else (args.debug_file or default_sidecar_path(state_path, ".grok-debug.log"))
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
        stall_timeout_secs=args.stall_timeout,
        no_web=args.no_web,
        allow_fetch=args.allow_fetch,
        allow_subagents=args.allow_subagents,
        with_memory=args.with_memory,
        add_dirs=add_dirs,
        rules_text=args.rules,
        json_schema=args.json_schema,
        trace_file=trace_file,
        debug_file=debug_file,
        legacy_json=args.legacy_json,
    )

    debate_status = "proposed" if max_rounds > 0 else "round_limit_reached"
    record_attempt(
        state_path=state_path,
        state={},
        phase="propose",
        cwd=cwd,
        model=model,
        effort=effort,
        resp=resp,
        topic=args.topic or raw_prompt[:120],
        round_num=0,
        max_debate_rounds=max_rounds,
        debate_status=debate_status if resp.get("ok") else None,
        add_dirs=add_dirs,
        update_research_session=True,
    )

    if not resp.get("ok"):
        resp["state_file"] = str(state_path) if state_path else None
        emit_json(resp, exit_code=int(resp.get("exit_code") or 1))

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(resp.get("result", "") + "\n", encoding="utf-8", newline="\n")

    emit_json(
        {
            "ok": True,
            "phase": "propose",
            "round": 0,
            "max_debate_rounds": max_rounds,
            "remaining_debate_rounds": max_rounds,
            "session_id": resp.get("session_id"),
            "cwd": cwd,
            "grok_reported_cwd": resp.get("grok_reported_cwd"),
            "add_dirs": add_dirs,
            "model": model,
            "effort": effort,
            "models_used": resp.get("models_used"),
            "num_turns": resp.get("num_turns"),
            "duration_ms": resp.get("duration_ms"),
            "usage": resp.get("usage"),
            "state_file": str(state_path) if state_path else None,
            "trace_file": trace_file,
            "debug_file": debug_file,
            "out_file": args.out,
            "result": resp.get("result"),
        },
        exit_code=0,
    )


def cmd_debate(args: argparse.Namespace) -> None:
    grok_bin = resolve_grok_bin(args.bin)
    env, auth_source = load_env_with_auth(args.env_file, grok_bin=grok_bin)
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
    cwd = to_local_path(state.get("cwd"), os.path.realpath(args.cwd))
    add_dirs = merge_add_dirs(args.add_dir, state.get("add_dirs"))
    model = args.model or state.get("model") or DEFAULT_MODEL
    effort = args.effort or state.get("research_effort") or state.get("effort") or DEFAULT_RESEARCH_EFFORT

    raw_prompt = read_prompt_text(args.prompt, args.prompt_file)
    full_prompt = build_debate_prompt(
        raw_prompt,
        next_round,
        max_rounds,
        args.raw_prompt,
        no_web=args.no_web,
        allow_fetch=args.allow_fetch,
    )

    trace_file = args.trace_file or state.get("trace_file") or default_sidecar_path(state_path, ".trace.jsonl")
    debug_file = (
        None
        if args.no_debug_file
        else (args.debug_file or state.get("debug_file") or default_sidecar_path(state_path, ".grok-debug.log"))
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
        stall_timeout_secs=args.stall_timeout,
        resume_session_id=session_id,
        no_web=args.no_web,
        allow_fetch=args.allow_fetch,
        allow_subagents=args.allow_subagents,
        with_memory=args.with_memory,
        add_dirs=add_dirs,
        rules_text=args.rules,
        json_schema=args.json_schema,
        trace_file=trace_file,
        debug_file=debug_file,
        legacy_json=args.legacy_json,
    )

    verdict = detect_verdict(resp.get("result", "")) if resp.get("ok") else None
    if resp.get("ok"):
        if verdict == "CONVERGED":
            new_status = "converged"
        elif next_round >= max_rounds:
            new_status = "round_limit_reached"
        else:
            new_status = "debating"
    else:
        new_status = debate_status

    record_attempt(
        state_path=state_path,
        state=state,
        phase="debate",
        cwd=cwd,
        model=model,
        effort=effort,
        resp=resp,
        round_num=next_round if resp.get("ok") else current_round,
        max_debate_rounds=max_rounds,
        verdict=verdict,
        debate_status=new_status if resp.get("ok") else None,
        add_dirs=add_dirs,
        update_research_session=True,
    )

    if not resp.get("ok"):
        resp["state_file"] = str(state_path)
        emit_json(resp, exit_code=int(resp.get("exit_code") or 1))

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(resp.get("result", "") + "\n", encoding="utf-8", newline="\n")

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
            "cwd": cwd,
            "grok_reported_cwd": resp.get("grok_reported_cwd"),
            "add_dirs": add_dirs,
            "model": model,
            "effort": effort,
            "models_used": resp.get("models_used"),
            "num_turns": resp.get("num_turns"),
            "duration_ms": resp.get("duration_ms"),
            "usage": resp.get("usage"),
            "state_file": str(state_path),
            "trace_file": trace_file,
            "debug_file": debug_file,
            "out_file": args.out,
            "result": resp.get("result"),
        },
        exit_code=0,
    )


def cmd_exec(args: argparse.Namespace) -> None:
    grok_bin = resolve_grok_bin(args.bin)
    env, auth_source = load_env_with_auth(args.env_file, grok_bin=grok_bin)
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

    # Circuit breaker: allow at most 1 automatic resume after max_turn_requests / timeout / stall.
    if (args.resume_last or args.resume) and state:
        prior_resumes = max(
            int(state.get("exec_interrupted_resumes", 0)),
            int(state.get("exec_max_turn_resumes", 0)),
        )
        if (
            state.get("last_stop_reason") in ("max_turn_requests", "timeout", "stall_timeout")
            and prior_resumes > MAX_TURN_RESUME_CAP
            and not is_revision
        ):
            emit_json(
                {
                    "ok": False,
                    "error": (
                        f"Exec interrupted resume cap reached ({prior_resumes} consecutive failures, "
                        f"last_stop_reason={state.get('last_stop_reason')}). "
                        "Split the assignment into smaller batches or finish directly as Gemini."
                    ),
                    "last_stop_reason": state.get("last_stop_reason"),
                    "exec_interrupted_resumes": prior_resumes,
                },
                exit_code=3,
            )

    resume_id = args.resume
    fork_session = bool(args.fork_session)
    if args.from_research:
        if not state.get("research_session_id"):
            emit_json(
                {"ok": False, "error": "--from-research requires research_session_id in --state."},
                exit_code=2,
            )
        resume_id = state["research_session_id"]
        fork_session = True
    elif args.resume_last:
        resume_id = state.get("last_failed_session_id") or state.get("exec_session_id")
        if not resume_id:
            emit_json(
                {"ok": False, "error": "--resume-last found no session_id in --state."},
                exit_code=2,
            )
    elif not resume_id and is_revision and state.get("exec_session_id"):
        resume_id = state["exec_session_id"]

    cwd_candidate = (
        state.get("exec_cwd") or state.get("cwd")
        if (resume_id and state)
        else None
    )
    cwd = to_local_path(cwd_candidate, os.path.realpath(args.cwd))
    add_dirs = merge_add_dirs(args.add_dir, state.get("add_dirs"))

    model = args.model or state.get("model") or DEFAULT_MODEL
    effort = args.effort or DEFAULT_EXEC_EFFORT
    no_web = True if (args.no_web or not args.allow_web) else False

    deny_rules: list[str] = []
    if not args.no_default_denies:
        deny_rules.extend(DEFAULT_EXEC_DENY_RULES)
    if args.deny:
        deny_rules.extend(args.deny)

    raw_prompt = read_prompt_text(args.prompt, args.prompt_file)
    full_prompt = build_exec_prompt(
        raw_prompt,
        args.raw_prompt,
        is_revision=is_revision,
        wsl_win_exe=is_wsl_windows_exe(grok_bin),
        no_shell=args.no_shell,
    )

    trace_file = args.trace_file or state.get("trace_file") or default_sidecar_path(state_path, ".trace.jsonl")
    debug_file = (
        None
        if args.no_debug_file
        else (args.debug_file or state.get("debug_file") or default_sidecar_path(state_path, ".grok-debug.log"))
    )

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
        stall_timeout_secs=args.stall_timeout,
        resume_session_id=resume_id,
        fork_session=fork_session,
        no_web=no_web,
        allow_subagents=args.allow_subagents,
        allow_plan=args.allow_plan,
        no_shell=args.no_shell,
        with_memory=args.with_memory,
        deny_rules=deny_rules,
        add_dirs=add_dirs,
        worktree=args.worktree,
        worktree_ref=args.worktree_ref,
        rules_text=args.rules,
        json_schema=args.json_schema,
        trace_file=trace_file,
        debug_file=debug_file,
        legacy_json=args.legacy_json,
    )

    effective_local_cwd = to_local_path(resp.get("cwd"), cwd)
    changed, git_err = git_changed_files(effective_local_cwd)
    crlf_files = scan_crlf_files(effective_local_cwd, changed) if changed else []

    bridge_checks: list[dict[str, Any]] | None = None
    accept_all_passed: bool | None = None
    if resp.get("ok") and args.accept_cmd:
        bridge_checks = run_accept_commands(
            args.accept_cmd, effective_local_cwd, timeout_secs=args.accept_timeout
        )
        accept_all_passed = all(c["ok"] for c in bridge_checks)
        if not accept_all_passed:
            resp = dict(resp)
            resp["ok"] = False
            resp["stop_reason"] = "accept_cmd_failed"
            resp["exit_code"] = 124 if any(c["exit_code"] == 124 for c in bridge_checks) else 1
            resp["error"] = "One or more --accept-cmd checks failed."

    cur_rev = int(state.get("review_round", 0))
    new_review_round = cur_rev + (1 if (is_revision and resp.get("ok")) else 0)
    phase_name = "exec_revision" if is_revision else "exec"

    updated_state = record_attempt(
        state_path=state_path,
        state=state,
        phase=phase_name,
        cwd=effective_local_cwd,
        model=model,
        effort=effort,
        resp=resp,
        topic=args.topic or raw_prompt[:120],
        review_round=new_review_round if resp.get("ok") else cur_rev,
        max_review_rounds=max_review_rounds,
        add_dirs=add_dirs,
        git_status=changed,
        git_status_error=git_err,
        crlf_files=crlf_files,
        bridge_checks=bridge_checks,
        update_exec_session=True,
    )

    if not resp.get("ok"):
        resp["cwd"] = effective_local_cwd
        resp["git_status"] = changed
        resp["git_status_error"] = git_err
        resp["crlf_files"] = crlf_files
        resp["resume_required"] = updated_state.get("resume_required", False)
        resp["state_file"] = str(state_path) if state_path else None
        if bridge_checks is not None:
            resp["bridge_checks"] = bridge_checks
            resp["accept_all_passed"] = False
        out_exit = int(resp.get("exit_code") or 1)
        if (
            resp.get("stop_reason") in ("max_turn_requests", "timeout", "stall_timeout")
            and int(updated_state.get("exec_interrupted_resumes", 0)) > MAX_TURN_RESUME_CAP
        ):
            out_exit = 3
        emit_json(resp, exit_code=out_exit)

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(resp.get("result", "") + "\n", encoding="utf-8", newline="\n")

    payload: dict[str, Any] = {
        "ok": True,
        "phase": phase_name,
        "review_round": new_review_round,
        "max_review_rounds": max_review_rounds,
        "remaining_review_rounds": max(0, max_review_rounds - new_review_round),
        "session_id": resp.get("session_id") or resume_id,
        "cwd": effective_local_cwd,
        "grok_reported_cwd": resp.get("grok_reported_cwd"),
        "add_dirs": add_dirs,
        "model": model,
        "effort": effort,
        "models_used": resp.get("models_used"),
        "stop_reason": resp.get("stop_reason"),
        "num_turns": resp.get("num_turns"),
        "tool_calls_count": resp.get("tool_calls_count"),
        "duration_ms": resp.get("duration_ms"),
        "usage": resp.get("usage"),
        "git_status": changed,
        "git_status_error": git_err,
        "crlf_files": crlf_files,
        "state_file": str(state_path) if state_path else None,
        "trace_file": trace_file,
        "debug_file": debug_file,
        "out_file": args.out,
        "result": resp.get("result"),
    }
    if bridge_checks is not None:
        payload["bridge_checks"] = bridge_checks
        payload["accept_all_passed"] = all(c["ok"] for c in bridge_checks)
    emit_json(payload, exit_code=0)


def cmd_review(args: argparse.Namespace) -> None:
    """Reverse adversarial code review: Gemini implements, Grok audits read-only."""
    grok_bin = resolve_grok_bin(args.bin)
    env, auth_source = load_env_with_auth(args.env_file, grok_bin=grok_bin)
    if auth_source == "none":
        emit_json(
            {"ok": False, "error": f"Missing auth. Configure {args.env_file} or CURSOR_API_KEY."},
            exit_code=2,
        )

    state_path = Path(args.state) if args.state else None
    state = load_state(state_path) if state_path else {}
    resume_id = args.resume
    if args.resume_last:
        resume_id = state.get("last_failed_session_id") or state.get("research_session_id")
        if not resume_id:
            emit_json({"ok": False, "error": "--resume-last found no session_id in --state."}, exit_code=2)

    cwd = to_local_path(state.get("cwd") if (resume_id and state) else None, os.path.realpath(args.cwd))
    add_dirs = merge_add_dirs(args.add_dir, state.get("add_dirs") if state else None)
    model = args.model or state.get("model") or DEFAULT_MODEL
    effort = args.effort or DEFAULT_RESEARCH_EFFORT

    diff_text = ""
    if args.diff_file:
        dp = Path(args.diff_file)
        if not dp.is_file():
            emit_json({"ok": False, "error": f"Diff file not found: {args.diff_file}"}, exit_code=2)
        diff_text = dp.read_text(encoding="utf-8", errors="replace").strip()
    elif args.git_diff and not resume_id:
        diff_text, diff_err = git_working_diff(cwd)
        if diff_err:
            emit_json({"ok": False, "error": f"Failed to collect git diff: {diff_err}"}, exit_code=2)

    user_prompt = read_prompt_text(args.prompt, args.prompt_file, allow_empty=bool(diff_text or resume_id))
    if not user_prompt and not diff_text:
        if resume_id:
            user_prompt = "Continue from your completed reads and output the concise structured review now."
        else:
            emit_json(
                {"ok": False, "error": "Provide --diff-file, --git-diff, --prompt-file, or --prompt."},
                exit_code=2,
            )

    full_prompt = build_review_prompt(user_prompt, diff_text, raw=args.raw_prompt)
    trace_file = args.trace_file or state.get("trace_file") or default_sidecar_path(state_path, ".trace.jsonl")
    debug_file = (
        None
        if args.no_debug_file
        else (args.debug_file or state.get("debug_file") or default_sidecar_path(state_path, ".grok-debug.log"))
    )

    resp = invoke_grok(
        grok_bin=grok_bin,
        env=env,
        prompt_text=full_prompt,
        cwd=cwd,
        model=model,
        effort=effort,
        mode="review",
        max_turns=args.max_turns,
        timeout_secs=args.timeout,
        stall_timeout_secs=args.stall_timeout,
        resume_session_id=resume_id,
        no_web=True,
        allow_subagents=False,
        with_memory=args.with_memory,
        add_dirs=add_dirs,
        rules_text=args.rules,
        json_schema=args.json_schema,
        trace_file=trace_file,
        debug_file=debug_file,
        legacy_json=args.legacy_json,
    )

    verdict = detect_verdict(resp.get("result", "")) if resp.get("ok") else None
    record_attempt(
        state_path=state_path,
        state=state,
        phase="review",
        cwd=cwd,
        model=model,
        effort=effort,
        resp=resp,
        topic=args.topic or "reverse-code-review",
        verdict=verdict,
        add_dirs=add_dirs,
    )

    if not resp.get("ok"):
        resp["state_file"] = str(state_path) if state_path else None
        emit_json(resp, exit_code=int(resp.get("exit_code") or 1))

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(resp.get("result", "") + "\n", encoding="utf-8", newline="\n")

    emit_json(
        {
            "ok": True,
            "phase": "review",
            "verdict": verdict,
            "session_id": resp.get("session_id"),
            "cwd": cwd,
            "grok_reported_cwd": resp.get("grok_reported_cwd"),
            "add_dirs": add_dirs,
            "model": model,
            "effort": effort,
            "num_turns": resp.get("num_turns"),
            "duration_ms": resp.get("duration_ms"),
            "usage": resp.get("usage"),
            "state_file": str(state_path) if state_path else None,
            "trace_file": trace_file,
            "debug_file": debug_file,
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
    wasted_duration_ms = 0
    attempts_failed = 0
    rounds_summary: list[dict[str, Any]] = []

    for item in state.get("history", []):
        u = item.get("usage") or {}
        in_tok = int(u.get("input_tokens") or u.get("inputTokens") or 0)
        out_tok = int(u.get("output_tokens") or u.get("outputTokens") or 0)
        cache_tok = int(u.get("cache_read_input_tokens") or u.get("cacheReadTokens") or 0)
        reason_tok = int(u.get("reasoning_tokens") or u.get("reasoningTokens") or 0)
        dur_ms = int(item.get("duration_ms") or 0)
        item_ok = item.get("ok", True)
        if not item_ok:
            attempts_failed += 1
            wasted_duration_ms += dur_ms

        total_in += in_tok
        total_out += out_tok
        total_cache += cache_tok
        total_reasoning += reason_tok
        total_duration_ms += dur_ms
        rounds_summary.append(
            {
                "phase": item.get("phase"),
                "ok": item_ok,
                "exit_code": item.get("exit_code", 0 if item_ok else 1),
                "round": item.get("round")
                if item.get("round") is not None
                else item.get("review_round"),
                "stop_reason": item.get("stop_reason"),
                "verdict": item.get("verdict"),
                "num_turns": item.get("num_turns"),
                "duration_ms": dur_ms,
                "tokens": {
                    "uncached_input": in_tok,
                    "cache_read_input": cache_tok,
                    "output": out_tok,
                    "reasoning": reason_tok,
                },
            }
        )

    denom = total_in + total_cache
    cache_hit_ratio = round(total_cache / denom, 4) if denom > 0 else 0.0
    debate_round = int(state.get("debate_round", 0))
    max_debate = int(state.get("max_debate_rounds", DEFAULT_MAX_DEBATE_ROUNDS))
    review_round = int(state.get("review_round", 0))
    max_review = int(state.get("max_review_rounds", DEFAULT_MAX_REVIEW_ROUNDS))

    last_git_err = None
    for item in reversed(state.get("history", [])):
        if "git_status_error" in item:
            last_git_err = item.get("git_status_error")
            break

    emit_json(
        {
            "ok": True,
            "state_schema_version": state.get("version", 1),
            "state_file": str(state_path),
            "topic": state.get("topic"),
            "cwd": state.get("cwd"),
            "grok_reported_cwd": state.get("grok_reported_cwd"),
            "add_dirs": state.get("add_dirs", []),
            "model": state.get("model"),
            "effort": state.get("effort"),
            "research_session_id": state.get("research_session_id"),
            "debate_round": debate_round,
            "max_debate_rounds": max_debate,
            "remaining_debate_rounds": max(0, max_debate - debate_round),
            "debate_status": state.get("debate_status"),
            "exec_session_id": state.get("exec_session_id"),
            "last_failed_session_id": state.get("last_failed_session_id"),
            "review_round": review_round,
            "max_review_rounds": max_review,
            "remaining_review_rounds": max(0, max_review - review_round),
            "last_exit_code": state.get("last_exit_code"),
            "last_stop_reason": state.get("last_stop_reason"),
            "resume_required": bool(state.get("resume_required", False)),
            "trace_file": state.get("trace_file"),
            "debug_file": state.get("debug_file"),
            "git_status_error": last_git_err,
            "attempts_total": len(state.get("history", [])),
            "attempts_failed": attempts_failed,
            "total_duration_ms": total_duration_ms,
            "wasted_duration_ms": wasted_duration_ms,
            "cache_hit_ratio": cache_hit_ratio,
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


# ---------------------------------------------------------------------------
# CLI argument parser
# ---------------------------------------------------------------------------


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
        help="Reasoning effort override (research default: high; exec default: medium)",
    )
    parser.add_argument("--cwd", default=os.getcwd(), help="Working directory for Grok")
    parser.add_argument(
        "--legacy-json",
        action="store_true",
        help="Force non-streaming `--output-format json` instead of `stream-json`",
    )


def add_invocation_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--prompt", default=None, help="Inline prompt text")
    parser.add_argument("--prompt-file", default=None, help="Path to prompt markdown/text file")
    parser.add_argument(
        "--raw-prompt",
        action="store_true",
        help="Send prompt without role/format framing (retains minimal tool safety prefix)",
    )
    parser.add_argument("--out", default=None, help="Write Grok's text output to this file")
    parser.add_argument(
        "--add-dir",
        action="append",
        default=[],
        help="Additional directory Grok may inspect/work in (repeatable; persisted in state)",
    )
    parser.add_argument(
        "--with-memory",
        action="store_true",
        help="Allow Grok cross-session memory (disabled by default for clean isolation)",
    )
    parser.add_argument(
        "--stall-timeout",
        type=int,
        default=DEFAULT_STALL_TIMEOUT,
        help=f"Fail fast (exit 125) if stream emits no events for N seconds (0 disables; default: {DEFAULT_STALL_TIMEOUT})",
    )
    parser.add_argument("--rules", default=None, help="Extra system-prompt rules passed to Grok")
    parser.add_argument("--json-schema", default=None, help="JSON schema for structured output")
    parser.add_argument("--trace-file", default=None, help="Override NDJSON stream trace output path")
    parser.add_argument("--debug-file", default=None, help="Override Grok CLI debug log path")
    parser.add_argument(
        "--no-debug-file",
        action="store_true",
        help="Disable automatic `--debug-file` sidecar creation when `--state` is set",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="grok_bridge.py",
        description="Cross-platform Gemini (Antigravity) <-> Grok (Cursor CLI) collaboration bridge v2.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_check = sub.add_parser("check", help="Verify CLI, capabilities, credentials, and optional live ping")
    add_common_args(p_check)
    p_check.add_argument("--live", action="store_true", help="Run a live PONG test call to Grok")
    p_check.set_defaults(func=cmd_check)

    p_prop = sub.add_parser(
        "propose", help="Mode B Round 0: independent read-only technical proposal from Grok"
    )
    add_common_args(p_prop)
    add_invocation_args(p_prop)
    p_prop.add_argument("--no-web", action="store_true", help="Disable WebSearch (Read/Glob/Grep only)")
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
        help="Opt-in direct URL fetch in read-only mode (default allows only Read/Glob/Grep/WebSearch)",
    )
    p_prop.add_argument(
        "--allow-subagents",
        action="store_true",
        help="Allow nested subagents during research (disabled by default via --no-subagents)",
    )
    p_prop.set_defaults(func=cmd_propose)

    p_deb = sub.add_parser(
        "debate", help="Mode B Rounds 1..K: bounded cross-critique resuming Grok's research session"
    )
    add_common_args(p_deb)
    add_invocation_args(p_deb)
    p_deb.add_argument("--no-web", action="store_true", help="Disable WebSearch (Read/Glob/Grep only)")
    p_deb.add_argument("--state", required=True, help="Path to debate JSON state file")
    p_deb.add_argument("--resume", default=None, help="Override session ID to resume")
    p_deb.add_argument("--max-turns", type=int, default=DEFAULT_RESEARCH_MAX_TURNS)
    p_deb.add_argument("--timeout", type=int, default=DEFAULT_RESEARCH_TIMEOUT)
    p_deb.add_argument("--allow-fetch", action="store_true", help="Opt-in direct URL fetch")
    p_deb.add_argument("--allow-subagents", action="store_true", help="Opt-in nested subagents")
    p_deb.add_argument(
        "--override-converged",
        action="store_true",
        help="Allow one more round if state was marked converged (still respects max_debate_rounds)",
    )
    p_deb.set_defaults(func=cmd_debate)

    p_exec = sub.add_parser(
        "exec", help="Mode A execution/implementation (or targeted revision) via Grok"
    )
    add_common_args(p_exec)
    add_invocation_args(p_exec)
    p_exec.add_argument("--state", default=None, help="Optional JSON state file for tracking")
    p_exec.add_argument("--topic", default=None, help="Short label when creating a new state file")
    p_exec.add_argument("--resume", default=None, help="Resume an existing Grok execution session")
    p_exec.add_argument(
        "--resume-last",
        action="store_true",
        help="Resume the last failed/interrupted session recorded in --state (does not increment review_round)",
    )
    p_exec.add_argument(
        "--from-research",
        action="store_true",
        help="Mode C handoff: fork from state's research_session_id (implies --fork-session)",
    )
    p_exec.add_argument(
        "--fork-session",
        action="store_true",
        help="Create a new forked session ID when resuming instead of mutating the parent session",
    )
    p_exec.add_argument(
        "--revision",
        action="store_true",
        help="Mark this call as a post-review revision (increments bounded review_round on success)",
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
        "--allow-web",
        action="store_true",
        help="Enable web search during exec (disabled by default for faster, deterministic coding)",
    )
    p_exec.add_argument(
        "--no-web",
        action="store_true",
        help="Disable web search during exec (already the default; kept for backwards compatibility)",
    )
    p_exec.add_argument(
        "--no-shell",
        action="store_true",
        help="Strip Shell/Execute tools during exec so Grok edits files only (ideal for WSL2 -> grok.exe)",
    )
    p_exec.add_argument("--allow-plan", action="store_true", help="Allow plan mode during exec")
    p_exec.add_argument("--allow-subagents", action="store_true", help="Allow nested subagents during exec")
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
    p_exec.add_argument(
        "--accept-cmd",
        action="append",
        default=[],
        help="Post-exec verification command run locally by bridge in local cwd (repeatable)",
    )
    p_exec.add_argument(
        "--accept-timeout",
        type=int,
        default=DEFAULT_ACCEPT_TIMEOUT,
        help=f"Timeout in seconds per --accept-cmd (default: {DEFAULT_ACCEPT_TIMEOUT})",
    )
    p_exec.set_defaults(func=cmd_exec)

    p_rev = sub.add_parser(
        "review",
        help="Reverse adversarial code review: Gemini implements, Grok audits read-only",
    )
    add_common_args(p_rev)
    add_invocation_args(p_rev)
    p_rev.add_argument("--diff-file", default=None, help="Path to unified diff/patch file to review")
    p_rev.add_argument(
        "--git-diff",
        action="store_true",
        help="Automatically collect staged + unstaged `git diff` from --cwd",
    )
    p_rev.add_argument("--state", default=None, help="Optional JSON state file to append review entry")
    p_rev.add_argument("--topic", default=None, help="Short label for this code review")
    p_rev.add_argument("--resume", default=None, help="Resume an existing review session ID")
    p_rev.add_argument(
        "--resume-last",
        action="store_true",
        help="Resume the last failed/interrupted review session recorded in --state",
    )
    p_rev.add_argument("--max-turns", type=int, default=DEFAULT_REVIEW_MAX_TURNS)
    p_rev.add_argument("--timeout", type=int, default=DEFAULT_REVIEW_TIMEOUT)
    p_rev.set_defaults(func=cmd_review)

    p_stat = sub.add_parser("status", help="Inspect state file progress, sessions, failures, and token usage")
    p_stat.add_argument("--state", required=True, help="Path to JSON state file")
    p_stat.set_defaults(func=cmd_status)

    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
