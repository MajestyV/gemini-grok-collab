"""Zero-dependency cross-platform unittest suite for grok_bridge.py (v2)."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
BRIDGE_SCRIPT = SCRIPTS_DIR / "grok_bridge.py"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import grok_bridge  # noqa: E402


FAKE_CLI_BODY = r'''#!/usr/bin/env python3
"""Mock Grok CLI for cross-platform bridge unit tests."""
import json
import os
import sys
import time
from pathlib import Path

args = sys.argv[1:]
if "--help" in args:
    # Verify stdin is closed (EOF immediately); hang if open pipe blocks.
    _ = sys.stdin.read()
    print(
        "Options:\n"
        "  --output-format <plain, json, stream-json>\n"
        "  --tools <TOOLS>\n"
        "  --disallowed-tools <TOOLS>\n"
        "  --add-dir <DIR>\n"
        "  --fork-session\n"
        "  --debug-file <FILE>\n"
        "  --rules <RULES>\n"
        "  --json-schema <SCHEMA>\n"
        "  --no-plan\n"
        "  --no-subagents\n"
    )
    sys.exit(0)

# Ensure stdin is closed in real invocations too.
_ = sys.stdin.read()

def _arg_val(flag, default=None):
    if flag in args:
        i = args.index(flag)
        if i + 1 < len(args):
            return args[i + 1]
    return default

prompt_file = _arg_val("--prompt-file")
prompt_text = Path(prompt_file).read_text(encoding="utf-8") if prompt_file else ""
cwd_arg = _arg_val("--cwd", os.getcwd())
record_file = os.environ.get("MOCK_RECORD_FILE")
if record_file:
    Path(record_file).write_text(
        json.dumps({"argv": args, "prompt": prompt_text}, ensure_ascii=False),
        encoding="utf-8",
    )

scenario = os.environ.get("MOCK_SCENARIO", "ok")
sid = os.environ.get("MOCK_SESSION_ID", "11111111-2222-3333-4444-555555555555")
reported_cwd = os.environ.get("MOCK_REPORTED_CWD", cwd_arg)

def emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

emit({
    "type": "system",
    "subtype": "init",
    "apiKeySource": "env",
    "cwd": reported_cwd,
    "session_id": sid,
    "model": _arg_val("-m", "grok-4.7"),
    "permissionMode": _arg_val("--permission-mode", "default"),
})

if scenario == "stall":
    emit({"type": "tool_call", "subtype": "started", "tool_call": {"readToolCall": {}, "startedAtMs": 1}, "session_id": sid})
    time.sleep(20)
    sys.exit(0)

if scenario == "timeout":
    emit({"type": "tool_call", "subtype": "started", "tool_call": {"grepToolCall": {}, "startedAtMs": 1}, "session_id": sid})
    for i in range(40):
        emit({"type": "thinking", "subtype": "delta", "text": f"step{i} ", "session_id": sid})
        time.sleep(0.25)
    sys.exit(0)

if scenario == "max_turns":
    emit({"type": "tool_call", "subtype": "started", "tool_call": {"readToolCall": {}, "startedAtMs": 1}, "session_id": sid})
    emit({
        "type": "result",
        "subtype": "error_max_turns",
        "is_error": True,
        "stopReason": "max_turn_requests",
        "num_turns": 12,
        "duration_ms": 1500,
        "session_id": sid,
        "message": "Error: max turns reached",
        "result": "Partial read progress before hitting max turns.",
        "usage": {"input_tokens": 1000, "cache_read_input_tokens": 4000, "output_tokens": 200, "reasoning_tokens": 100},
    })
    sys.exit(1)

if scenario == "max_turns_rc0":
    emit({
        "type": "result",
        "subtype": "max_turns",
        "is_error": False,
        "stopReason": "max_turn_requests",
        "num_turns": 12,
        "duration_ms": 800,
        "session_id": sid,
        "result": "Ran out of turns despite rc=0",
        "usage": {"input_tokens": 200, "cache_read_input_tokens": 400, "output_tokens": 50, "reasoning_tokens": 20},
    })
    sys.exit(0)

if scenario == "write_crlf":
    target = Path(cwd_arg) / "win.txt"
    target.write_bytes(b"line1\r\nline2\r\n")

verdict_tail = ""
if scenario == "converged":
    verdict_tail = "\n\nVERDICT: CONVERGED"
elif scenario == "open_disagreement":
    verdict_tail = "\n\nVERDICT: OPEN_DISAGREEMENT"

result_text = f"MOCK_OK scenario={scenario}{verdict_tail}"
emit({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": result_text}]}, "session_id": sid})
emit({
    "type": "result",
    "subtype": "success",
    "is_error": False,
    "stopReason": "end_turn",
    "num_turns": 2,
    "duration_ms": 420,
    "session_id": sid,
    "request_id": "req-001",
    "result": result_text,
    "usage": {"input_tokens": 500, "cache_read_input_tokens": 1500, "output_tokens": 120, "reasoning_tokens": 60},
})
'''


def _make_fake_cli(tmp_dir: Path) -> str:
    if os.name == "nt":
        py_script = tmp_dir / "fake_grok.py"
        py_script.write_text(FAKE_CLI_BODY, encoding="utf-8", newline="\n")
        cmd_shim = tmp_dir / "fake_grok.cmd"
        cmd_shim.write_text(f'@echo off\r\n"{sys.executable}" "{py_script}" %*\r\n', encoding="utf-8")
        return str(cmd_shim)
    script = tmp_dir / "fake_grok.py"
    script.write_text(f"#!{sys.executable}\n" + FAKE_CLI_BODY.split("\n", 1)[1], encoding="utf-8", newline="\n")
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return str(script)


def _init_git_repo(repo_dir: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=str(repo_dir), stdin=subprocess.DEVNULL, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo_dir), stdin=subprocess.DEVNULL, check=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=str(repo_dir), stdin=subprocess.DEVNULL, check=True)
    (repo_dir / "README.md").write_text("hello\n", encoding="utf-8", newline="\n")
    subprocess.run(["git", "add", "README.md"], cwd=str(repo_dir), stdin=subprocess.DEVNULL, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo_dir), stdin=subprocess.DEVNULL, check=True)


def _run_bridge(args: list[str], extra_env: dict[str, str] | None = None) -> tuple[int, dict]:
    env = os.environ.copy()
    env["CURSOR_API_KEY"] = "test-dummy-key"
    if extra_env:
        env.update(extra_env)
    proc = subprocess.run(
        [sys.executable, str(BRIDGE_SCRIPT), *args],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    payload = json.loads(proc.stdout)
    return proc.returncode, payload


class TestCrossPlatformHelpers(unittest.TestCase):
    def test_unc_normalization_to_local_posix_path(self) -> None:
        if os.name == "nt":
            self.skipTest("POSIX UNC normalization test")
        with tempfile.TemporaryDirectory() as tmp:
            real_tmp = os.path.realpath(tmp)
            unc = r"\\wsl.localhost\Ubuntu-24.04" + real_tmp.replace("/", "\\")
            self.assertEqual(grok_bridge.to_local_path(unc, "/fallback"), real_tmp)
            unc_dollar = r"\\wsl$\Ubuntu" + real_tmp.replace("/", "\\")
            self.assertEqual(grok_bridge.to_local_path(unc_dollar, "/fallback"), real_tmp)
            unc_ext = r"\\?\UNC\wsl.localhost\Ubuntu-24.04" + real_tmp.replace("/", "\\")
            self.assertEqual(grok_bridge.to_local_path(unc_ext, "/fallback"), real_tmp)
            self.assertEqual(grok_bridge.to_local_path(None, "/fallback"), "/fallback")

    def test_to_cli_path_mnt_drive_fallback_and_empty_env_fallthrough(self) -> None:
        with mock.patch.object(grok_bridge, "is_wsl", return_value=True):
            with mock.patch("subprocess.run", side_effect=OSError("no wslpath")):
                self.assertEqual(
                    grok_bridge.to_cli_path("/mnt/c/Users/Alice/work", "/mnt/c/Users/Alice/.grok/bin/grok.exe"),
                    r"C:\Users\Alice\work",
                )
        with tempfile.TemporaryDirectory() as tmp:
            empty_env = Path(tmp) / "empty.env"
            empty_env.write_text("# comment only\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"XAI_API_KEY": "xai-fallback"}, clear=True):
                env, src = grok_bridge.load_env_with_auth(str(empty_env))
                self.assertEqual(src, "env:XAI_API_KEY")
                self.assertEqual(env["XAI_API_KEY"], "xai-fallback")

    def test_to_cli_path_identity_outside_wsl_exe(self) -> None:
        with mock.patch.object(grok_bridge, "is_wsl", return_value=False):
            self.assertEqual(grok_bridge.to_cli_path("/tmp/demo", "/usr/bin/grok"), "/tmp/demo")
            self.assertEqual(grok_bridge.to_cli_path(r"C:\work\demo", r"C:\bin\grok.exe"), r"C:\work\demo")
        with mock.patch.object(grok_bridge, "is_wsl", return_value=True):
            # Native Linux grok inside WSL must NOT be translated to Windows paths!
            self.assertEqual(grok_bridge.to_cli_path("/tmp/demo", "/home/u/.grok/bin/grok"), "/tmp/demo")

    def test_wslenv_forwarding_only_for_wsl_windows_exe(self) -> None:
        with mock.patch.dict(os.environ, {"CURSOR_API_KEY": "k1", "WSLENV": "PATH/l"}, clear=False):
            with mock.patch.object(grok_bridge, "is_wsl", return_value=True):
                env_exe, src = grok_bridge.load_env_with_auth("/nonexistent", grok_bin="/mnt/c/Users/U/.grok/bin/grok.exe")
                self.assertEqual(src, "env:CURSOR_API_KEY")
                self.assertIn("CURSOR_API_KEY", env_exe["WSLENV"])
                self.assertIn("GROK_DISABLE_AUTOUPDATER", env_exe["WSLENV"])

                env_linux, _ = grok_bridge.load_env_with_auth("/nonexistent", grok_bin="/usr/local/bin/grok")
                self.assertEqual(env_linux["WSLENV"], "PATH/l")


class TestBridgeStreamingAndWorkflows(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_obj = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmp_obj.name)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        _init_git_repo(self.repo)
        self.other_repo = self.tmp / "skills_gallery"
        self.other_repo.mkdir()
        self.fake_bin = _make_fake_cli(self.tmp)
        self.record_file = self.tmp / "recorded.json"

    def tearDown(self) -> None:
        self.tmp_obj.cleanup()

    def test_check_probes_capabilities_with_closed_stdin(self) -> None:
        rc, res = _run_bridge(["check", "--bin", self.fake_bin])
        self.assertEqual(rc, 0)
        self.assertTrue(res["ok"])
        self.assertEqual(res["bridge_version"], grok_bridge.BRIDGE_VERSION)
        self.assertTrue(res["cli_capabilities"]["probe_ok"])
        self.assertTrue(res["cli_capabilities"]["supports_stream_json"])
        self.assertTrue(res["cli_capabilities"]["supports_tools"])
        self.assertTrue(res["cli_capabilities"]["supports_add_dir"])

    def test_propose_debate_tool_guards_and_add_dir_replay(self) -> None:
        state_file = self.tmp / "debate_state.json"
        out_r0 = self.tmp / "r0.md"
        rc, res = _run_bridge(
            [
                "propose",
                "--bin", self.fake_bin,
                "--cwd", str(self.repo),
                "--add-dir", str(self.other_repo),
                "--state", str(state_file),
                "--prompt", "Design architecture",
                "--out", str(out_r0),
            ],
            extra_env={"MOCK_RECORD_FILE": str(self.record_file), "MOCK_SCENARIO": "ok"},
        )
        self.assertEqual(rc, 0)
        self.assertTrue(res["ok"])
        self.assertTrue(Path(res["trace_file"]).is_file())
        rec = json.loads(self.record_file.read_text(encoding="utf-8"))
        argv = rec["argv"]
        self.assertIn("--tools", argv)
        self.assertEqual(argv[argv.index("--tools") + 1], "Read,Glob,Grep,WebSearch")
        self.assertNotIn("Fetch", argv)
        self.assertIn("--add-dir", argv)
        self.assertIn("Shell(*)", argv)
        self.assertIn("Bash(*)", argv)

        # Debate R1 must replay persisted add_dirs and converge.
        rc1, res1 = _run_bridge(
            [
                "debate",
                "--bin", self.fake_bin,
                "--state", str(state_file),
                "--no-web",
                "--prompt", "Critique round 1",
            ],
            extra_env={"MOCK_RECORD_FILE": str(self.record_file), "MOCK_SCENARIO": "converged"},
        )
        self.assertEqual(rc1, 0)
        self.assertEqual(res1["verdict"], "CONVERGED")
        self.assertTrue(res1["should_synthesize_now"])
        rec1 = json.loads(self.record_file.read_text(encoding="utf-8"))
        self.assertIn("--add-dir", rec1["argv"])
        self.assertEqual(rec1["argv"][rec1["argv"].index("--tools") + 1], "Read,Glob,Grep")

        # Debate R2 must be blocked by convergence guard (exit 3).
        rc2, res2 = _run_bridge(
            ["debate", "--bin", self.fake_bin, "--state", str(state_file), "--prompt", "Extra"],
        )
        self.assertEqual(rc2, 3)
        self.assertFalse(res2["ok"])

    def test_exec_unc_cwd_crlf_accept_cmd_and_no_shell(self) -> None:
        state_file = self.tmp / "exec_state.json"
        fake_unc = r"\\wsl.localhost\Ubuntu-24.04" + str(self.repo.resolve()).replace("/", "\\") if os.name != "nt" else str(self.repo.resolve())
        rc, res = _run_bridge(
            [
                "exec",
                "--bin", self.fake_bin,
                "--cwd", str(self.repo),
                "--state", str(state_file),
                "--no-shell",
                "--prompt", "Write win.txt",
                "--accept-cmd", f'"{sys.executable}" -c "print(123)"',
            ],
            extra_env={
                "MOCK_RECORD_FILE": str(self.record_file),
                "MOCK_SCENARIO": "write_crlf",
                "MOCK_REPORTED_CWD": fake_unc,
            },
        )
        self.assertEqual(rc, 0)
        self.assertEqual(res["effort"], "medium")
        self.assertEqual(res["cwd"], str(self.repo.resolve()))
        self.assertIsNone(res["git_status_error"])
        self.assertTrue(any("win.txt" in ln for ln in res["git_status"]))
        self.assertEqual(res["crlf_files"], ["win.txt"])
        self.assertTrue(res["accept_all_passed"])
        self.assertEqual(res["bridge_checks"][0]["exit_code"], 0)

        rec = json.loads(self.record_file.read_text(encoding="utf-8"))
        argv = rec["argv"]
        self.assertIn("--disable-web-search", argv)
        self.assertIn("--no-plan", argv)
        self.assertIn("--no-subagents", argv)
        self.assertIn("--disallowed-tools", argv)
        self.assertEqual(argv[argv.index("--disallowed-tools") + 1], "Shell,Execute")
        self.assertIn("Shell(rm -rf *)", argv)
        self.assertIn("Shell(git push*)", argv)

    def test_failed_accept_cmd_exits_nonzero_and_empty_history_status(self) -> None:
        state_file = self.tmp / "accept_fail.json"
        rc, res = _run_bridge(
            [
                "exec",
                "--bin", self.fake_bin,
                "--cwd", str(self.repo),
                "--state", str(state_file),
                "--prompt", "Do task",
                "--accept-cmd", f'"{sys.executable}" -c "import sys; sys.exit(2)"',
            ],
        )
        self.assertEqual(rc, 1)
        self.assertFalse(res["ok"])
        self.assertFalse(res["accept_all_passed"])
        self.assertEqual(res["stop_reason"], "accept_cmd_failed")

        empty_state = self.tmp / "empty_hist.json"
        empty_state.write_text(json.dumps({"version": 1, "topic": "empty", "history": []}), encoding="utf-8")
        rc_e, st_e = _run_bridge(["status", "--state", str(empty_state)])
        self.assertEqual(rc_e, 0)
        self.assertEqual(st_e["aggregate_tokens"]["output"], 0)

    def test_max_turns_rc0_and_multi_attempt_total_output_tokens(self) -> None:
        state_file = self.tmp / "mt_rc0.json"
        rc1, res1 = _run_bridge(
            ["exec", "--bin", self.fake_bin, "--cwd", str(self.repo), "--state", str(state_file), "--prompt", "Task"],
            extra_env={"MOCK_SCENARIO": "max_turns_rc0", "MOCK_SESSION_ID": "sess-rc0"},
        )
        self.assertEqual(rc1, 1)
        self.assertFalse(res1["ok"])
        self.assertEqual(res1["stop_reason"], "max_turn_requests")

        # Resume succeeds with 120 output tokens -> aggregate total_out must be 50 + 120 = 170!
        rc2, res2 = _run_bridge(
            ["exec", "--bin", self.fake_bin, "--state", str(state_file), "--resume-last", "--prompt", "Finish"],
            extra_env={"MOCK_SCENARIO": "ok", "MOCK_SESSION_ID": "sess-rc0"},
        )
        self.assertEqual(rc2, 0)
        self.assertTrue(res2["ok"])
        rc_s, st = _run_bridge(["status", "--state", str(state_file)])
        self.assertEqual(rc_s, 0)
        self.assertEqual(st["aggregate_tokens"]["output"], 170)

        # Verify stall timeout consecutive resume cap also trips exit 3.
        st_stall = self.tmp / "stall_cap.json"
        rc_a, _ = _run_bridge(
            ["exec", "--bin", self.fake_bin, "--cwd", str(self.repo), "--state", str(st_stall), "--timeout", "15", "--stall-timeout", "1", "--prompt", "S1"],
            extra_env={"MOCK_SCENARIO": "stall", "MOCK_SESSION_ID": "sess-s-cap"},
        )
        self.assertEqual(rc_a, 125)
        rc_b, _ = _run_bridge(
            ["exec", "--bin", self.fake_bin, "--state", str(st_stall), "--resume-last", "--timeout", "15", "--stall-timeout", "1", "--prompt", "S2"],
            extra_env={"MOCK_SCENARIO": "stall", "MOCK_SESSION_ID": "sess-s-cap"},
        )
        self.assertEqual(rc_b, 3)

    def test_max_turns_persists_session_resume_and_circuit_breaker(self) -> None:
        state_file = self.tmp / "mt_state.json"
        # 1st max_turn_requests -> exit 1, session_id persisted, resume_required=True.
        rc1, res1 = _run_bridge(
            ["exec", "--bin", self.fake_bin, "--cwd", str(self.repo), "--state", str(state_file), "--prompt", "Task"],
            extra_env={"MOCK_SCENARIO": "max_turns", "MOCK_SESSION_ID": "sess-mt-1"},
        )
        self.assertEqual(rc1, 1)
        self.assertEqual(res1["session_id"], "sess-mt-1")
        self.assertTrue(res1["resume_required"])
        st1 = json.loads(state_file.read_text(encoding="utf-8"))
        self.assertEqual(st1["exec_session_id"], "sess-mt-1")
        self.assertEqual(st1["last_failed_session_id"], "sess-mt-1")
        self.assertEqual(st1["exec_max_turn_resumes"], 1)

        # 2nd consecutive max_turn_requests via --resume-last -> exit 3 circuit breaker!
        rc2, res2 = _run_bridge(
            ["exec", "--bin", self.fake_bin, "--state", str(state_file), "--resume-last", "--prompt", "Write now"],
            extra_env={"MOCK_SCENARIO": "max_turns", "MOCK_SESSION_ID": "sess-mt-1"},
        )
        self.assertEqual(rc2, 3)
        self.assertEqual(res2["stop_reason"], "max_turn_requests")

        # Status accurately reports failed attempts & wasted duration.
        rc_s, st = _run_bridge(["status", "--state", str(state_file)])
        self.assertEqual(rc_s, 0)
        self.assertEqual(st["attempts_total"], 2)
        self.assertEqual(st["attempts_failed"], 2)
        self.assertGreater(st["wasted_duration_ms"], 0)
        self.assertGreater(st["cache_hit_ratio"], 0.7)

    def test_stall_timeout_and_hard_timeout_preserve_session_and_trace(self) -> None:
        st_stall = self.tmp / "stall_state.json"
        rc_stall, res_stall = _run_bridge(
            [
                "exec",
                "--bin", self.fake_bin,
                "--cwd", str(self.repo),
                "--state", str(st_stall),
                "--timeout", "15",
                "--stall-timeout", "1",
                "--prompt", "Stall test",
            ],
            extra_env={"MOCK_SCENARIO": "stall", "MOCK_SESSION_ID": "sess-stall"},
        )
        self.assertEqual(rc_stall, 125)
        self.assertEqual(res_stall["stop_reason"], "stall_timeout")
        self.assertEqual(res_stall["session_id"], "sess-stall")
        self.assertEqual(res_stall["last_tool"], "readToolCall")
        self.assertTrue(Path(res_stall["trace_file"]).is_file())

        st_hard = self.tmp / "hard_state.json"
        rc_hard, res_hard = _run_bridge(
            [
                "exec",
                "--bin", self.fake_bin,
                "--cwd", str(self.repo),
                "--state", str(st_hard),
                "--timeout", "2",
                "--stall-timeout", "10",
                "--prompt", "Timeout test",
            ],
            extra_env={"MOCK_SCENARIO": "timeout", "MOCK_SESSION_ID": "sess-hard"},
        )
        self.assertEqual(rc_hard, 124)
        self.assertEqual(res_hard["stop_reason"], "timeout")
        self.assertEqual(res_hard["session_id"], "sess-hard")
        self.assertEqual(res_hard["last_tool"], "grepToolCall")

    def test_mode_c_from_research_fork_and_reverse_review(self) -> None:
        state_file = self.tmp / "mode_c.json"
        rc0, _ = _run_bridge(
            ["propose", "--bin", self.fake_bin, "--cwd", str(self.repo), "--state", str(state_file), "--prompt", "Plan"],
            extra_env={"MOCK_SESSION_ID": "sess-research-99"},
        )
        self.assertEqual(rc0, 0)

        rc_e, _ = _run_bridge(
            ["exec", "--bin", self.fake_bin, "--state", str(state_file), "--from-research", "--prompt", "Build"],
            extra_env={"MOCK_RECORD_FILE": str(self.record_file), "MOCK_SESSION_ID": "sess-fork-100"},
        )
        self.assertEqual(rc_e, 0)
        rec = json.loads(self.record_file.read_text(encoding="utf-8"))
        self.assertIn("-r", rec["argv"])
        self.assertEqual(rec["argv"][rec["argv"].index("-r") + 1], "sess-research-99")
        self.assertIn("--fork-session", rec["argv"])

        # Modify a file and run reverse `review --git-diff`.
        (self.repo / "README.md").write_text("hello\nworld\n", encoding="utf-8", newline="\n")
        rc_r, res_r = _run_bridge(
            [
                "review",
                "--bin", self.fake_bin,
                "--cwd", str(self.repo),
                "--git-diff",
                "--state", str(state_file),
            ],
            extra_env={"MOCK_RECORD_FILE": str(self.record_file), "MOCK_SCENARIO": "converged"},
        )
        self.assertEqual(rc_r, 0)
        self.assertEqual(res_r["phase"], "review")
        self.assertEqual(res_r["verdict"], "CONVERGED")
        rec_r = json.loads(self.record_file.read_text(encoding="utf-8"))
        self.assertIn("+world", rec_r["prompt"])
        self.assertEqual(rec_r["argv"][rec_r["argv"].index("--tools") + 1], "Read,Glob,Grep")
        self.assertIn("--disable-web-search", rec_r["argv"])

    def test_v1_state_backward_compatibility(self) -> None:
        v1_path = self.tmp / "legacy_v1.json"
        v1_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "topic": "legacy",
                    "cwd": str(self.repo),
                    "model": "grok-4.7",
                    "effort": "high",
                    "research_session_id": "old-sid",
                    "debate_round": 1,
                    "max_debate_rounds": 2,
                    "debate_status": "converged",
                    "history": [
                        {
                            "phase": "propose",
                            "round": 0,
                            "duration_ms": 1000,
                            "usage": {"input_tokens": 100, "cache_read_input_tokens": 300, "output_tokens": 50, "reasoning_tokens": 20},
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        rc, st = _run_bridge(["status", "--state", str(v1_path)])
        self.assertEqual(rc, 0)
        self.assertEqual(st["state_schema_version"], 1)
        self.assertEqual(st["attempts_total"], 1)
        self.assertEqual(st["attempts_failed"], 0)
        self.assertAlmostEqual(st["cache_hit_ratio"], 0.75)


if __name__ == "__main__":
    unittest.main()
