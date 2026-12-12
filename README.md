# gemini-grok-collab (v2)

面向 **Google Antigravity (Gemini)** 与 **Cursor/Grok CLI**（默认 `grok-4.7`：研究/审查 `high`、代码执行 `medium`）的跨平台多智能体协同研究与工程开发 Skill。

- **Gemini（Antigravity）**：规划、任务拆解、独立审查、本地验证、大批量回退实现与最终路线整合。
- **Grok（Cursor/Grok CLI）**：复杂研究盲提案与受控辩论、分批代码实现，以及对 Gemini 改动的反向只读代码审查。

---

## 全平台能力边界（Windows / macOS / 原生 Linux / WSL2）

桥接脚本 [grok_bridge.py](./scripts/grok_bridge.py) 仅使用 **Python 3.10+ 标准库（零第三方依赖）**，完整适配四种常见运行形态：

| 运行环境 | Python 命令 | CLI 探测策略 | 超时/卡死进程清理 | 路径与环境变量处理 |
| :--- | :--- | :--- | :--- | :--- |
| **原生 Windows** | `python` | `PATH`、`~/.grok/bin/grok.exe`、`~/.local/bin/grok.exe` | `CREATE_NEW_PROCESS_GROUP` + `taskkill /F /T` | 原生路径；强制 UTF-8 I/O（防 GBK 乱码）；线程队列读取流式输出（规避 Win32 `select()` 限制） |
| **原生 macOS** | `python3` | `PATH`、`~/.grok/bin/grok`、`/opt/homebrew/bin/grok`、`/usr/local/bin/grok` | `start_new_session=True` + 进程组 `SIGTERM`/`SIGKILL` | 原生 POSIX 路径与环境变量 |
| **原生 Linux (Ubuntu)** | `python3` | `PATH`、`~/.grok/bin/grok`、`~/.local/bin/grok` | `start_new_session=True` + 进程组 `SIGTERM`/`SIGKILL` | 原生 POSIX 路径与环境变量 |
| **WSL2 Ubuntu → Linux `grok`** | `python3` | 优先命中 WSL 内原生 Linux `grok` | POSIX 进程组终止 | 原生 POSIX 路径，不触发 `.exe` 翻译 |
| **WSL2 Ubuntu → Windows `grok.exe`** | `python3` | 兜底自动探测 `/mnt/c/Users/*/.grok/bin/grok.exe` | POSIX 进程组终止 | 入参 `wslpath -w` 翻译；回传 UNC `\\wsl.localhost\...` 自动还原为 Linux 路径供 `git status` 与 `--accept-cmd` 使用；自动通过 `WSLENV` 透传密钥并扫描 `crlf_files` |

---

## 核心功能与模式

| 协同模式 | 适用场景 | 核心流程 | 可靠性与安全护栏 |
| :--- | :--- | :--- | :--- |
| **Mode A：工程执行 (`exec`)** | 编码实现、重构、脚本编写、Bug 修复 | **Gemini 拆解（≤ 5–8 文件/批）** → **Grok 实现** → **Gemini 独立审 Diff 与自跑测试** | 默认 `effort=medium`、`--no-web`、`--no-plan`、`--no-subagents`、`max_turns=12`；覆盖 `Bash`/`Shell` 危险命令 `--deny`；可选 `--no-shell` 纯改文件与 `--accept-cmd` 本地验收；返工上限 2 轮、超轮续跑最多 1 次（退出码 `3` 止损） |
| **Mode B：研究辩论 (`propose`/`debate`)** | 架构选型、算法对比、多仓库调研 | **Round 0 盲独立提案** → **独立事实核查 + 限轮交叉辩论** → **Gemini 双轨交付** | 强制 `dontAsk` + 实证白名单 `--tools Read,Glob,Grep[,WebSearch]` + 禁用 `Shell`/`Execute`；支持 `--add-dir` 多仓库只读；最多 2 轮辩论（硬上限 3 轮），检测 `VERDICT: CONVERGED` 提前收敛 |
| **Mode C：研究 → 实现闭环** | 先定路线再落地的复杂任务 | 先跑 **Mode B** → `exec --from-research`（`--fork-session` 复用调研缓存而不污染辩论会话） | 同一 `state.json`（Schema v2，兼容 v1）追踪全流程成功/失败尝试、耗时、缓存命中率与 Token |
| **反向代码审查 (`review`)** | Gemini 直接落地后保持双模型交叉把关 | Gemini 实现并测试 → `grok_bridge.py review --git-diff` 只读对抗审查 | 严格只读 `Read/Glob/Grep` + `effort=high` + `--no-web`，输出带 `VERDICT` 的结构化审查结论 |

### v2 核心工程升级亮点
- **实时流式执行与卡死看门狗**：所有子命令默认关闭 `stdin`（`DEVNULL`，根治 WSL2 下 `.exe` 挂起），使用 `Popen` + `--output-format stream-json` 实时落盘 `<state>.trace.jsonl`，首行即抓取 `session_id`；新增独立 `--stall-timeout`（默认 240s 无事件返回退出码 `125`）与硬超时（`124`），失败时同样完整保留 `session_id` 与诊断信息。
- **全结果持久化 (`record_attempt`)**：无论成功、非零退出、`max_turn_requests`、卡死还是超时，都会写入 `state.json` 并支持 `--resume-last` 一键续跑；`status` 精准统计失败次数、损耗耗时（`wasted_duration_ms`）与缓存命中率（`cache_hit_ratio`）。

---

## 目录结构

```text
gemini-grok-collab/
├── SKILL.md                      # Antigravity Skill 主指令与协同 SOP（v2）
├── README.md                     # 跨平台能力边界、安装与命令手册
├── .gitignore                    # 忽略凭据、缓存与临时日志
├── scripts/
│   └── grok_bridge.py            # 纯 Python 3.10+ 标准库跨平台桥接器（v2）
├── references/
│   └── prompt-templates.md       # 盲提案、辩论、执行、返工、整合与反向审查模板
└── tests/
    └── test_bridge.py            # 零依赖跨平台 unittest 回归测试套件
```

---

## 安装、认证与自检

1. **安装路径**：放至 Antigravity 全局技能目录 `~/.gemini/config/skills/gemini-grok-collab/`（避免放进 `~/.agents/skills/` 引发 Grok 自递归加载）。
2. **凭据配置**（切勿提交进仓库）：
   - **Linux / macOS / WSL2**：
     ```bash
     mkdir -p ~/.grok && umask 077
     printf 'CURSOR_API_KEY=%s\n' '<你的_CURSOR_API_KEY>' > ~/.grok/cursor_api_key.env
     chmod 600 ~/.grok/cursor_api_key.env
     ```
   - **Windows (PowerShell)**：
     ```powershell
     New-Item -ItemType Directory -Force -Path "$HOME\.grok" | Out-Null
     Set-Content -Path "$HOME\.grok\cursor_api_key.env" -Value "CURSOR_API_KEY=<你的_CURSOR_API_KEY>" -Encoding utf8
     ```
3. **验证环境与单元测试**：
   ```bash
   # 离线检查平台识别、CLI 路径、凭据来源与 --help 能力探测
   python3 ~/.gemini/config/skills/gemini-grok-collab/scripts/grok_bridge.py check

   # 联网探活（向 grok-4.7 发送 PONG）
   python3 ~/.gemini/config/skills/gemini-grok-collab/scripts/grok_bridge.py check --live

   # 运行桥接脚本跨平台单元测试
   python3 -m unittest discover -s ~/.gemini/config/skills/gemini-grok-collab/tests -v
   ```

---

## 子命令速查

| 子命令 | 用途 | 关键参数 |
| :--- | :--- | :--- |
| `check [--live]` | 检查平台形态、CLI 路径、凭据来源、`--help` 能力与可选探活 | `--bin`, `--env-file`, `--live` |
| `propose` | Mode B Round 0 盲提案 | `--state`, `--add-dir`, `--no-web`, `--max-rounds`, `--stall-timeout` |
| `debate` | Mode B Round 1..K 限轮辩论 | `--state`, `--add-dir`, `--override-converged` |
| `exec` | Mode A 实现执行 / 返工 / 续跑 | `--state`, `--no-shell`, `--allow-web`, `--resume-last`, `--from-research`, `--fork-session`, `--revision`, `--accept-cmd`, `--worktree` |
| `review` | 反向只读对抗代码审查 | `--git-diff` / `--diff-file`, `--add-dir`, `--state`, `--out` |
| `status` | 汇总会话、失败尝试、耗时损耗、缓存命中率与 Token | `--state` |
