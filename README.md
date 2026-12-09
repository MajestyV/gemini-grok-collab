# gemini-grok-collab

面向 **Google Antigravity (Gemini)** 与 **Cursor/Grok CLI**（默认使用 **`grok-4.7`** + **`high`** 推理强度）的多智能体协同研究与工程开发 Skill。

- **Gemini（Antigravity）**：负责规划、任务拆解、独立审查、本地验证以及多路线最终整合。
- **Grok（Cursor/Grok CLI）**：负责复杂研究任务的独立路线提出与受控辩论，以及编码/实验任务的落地实现。

---

## 核心功能

| 协同模式 | 适用场景 | 核心流程 | 防循环与安全机制 |
| :--- | :--- | :--- | :--- |
| **Mode A：工程执行与实现** | 编码实现、重构、脚本与实验运行、Bug 修复 | **Gemini 规划与任务拆解** → **Grok 执行与实现** → **Gemini 独立审查 Diff 与自跑测试** | 执行启用 `--always-approve` 并默认注入 `--deny` 护栏（拦截 `rm -rf`、`git push`、`git reset --hard`、`sudo`）；支持 `--worktree` 隔离改动；返工上限默认 **2 轮**（超限自动拦截，退出码 `3`） |
| **Mode B：复杂研究路线讨论** | 架构选型、算法/方法对比、开放式研究 | **Round 0 盲独立提案**（防止双方互相锚定）→ **独立事实核查 + 限轮交叉辩论**（复用会话与 Prompt Cache）→ **Gemini 双轨交付（正式报告 + 对话框核心摘要）** | 调研阶段强制只读（`--permission-mode dontAsk` + `--no-plan` + `--no-subagents` + 默认 `--disallowed-tools Fetch` 防止无头权限中断）；默认 `--timeout 600`、`--max-turns 10`；默认最多 **2 轮**辩论（硬上限 **3 轮**）；检测到 `VERDICT: CONVERGED` 提前收敛，超轮次由脚本硬拦截（退出码 `3`） |
| **Mode C：研究 → 实现闭环** | 需先定路线再落地的复杂任务 | 先跑 **Mode B** 确定最优路线 → 确认后转入 **Mode A** 拆解、实现与独立审查 | 同一 `state.json` 追踪全流程会话 ID、轮次与 Token 消耗 |

**Mode B 整合报告固定包含**：问题定义与约束、双方初始路线对比、讨论轮次与收敛状态、**双方共识点（Agreements）**、**核心分歧点与权衡分析（Disagreements & Trade-offs，含可证伪判定条件）**，以及 **Gemini 推荐最优路线（可择优或融合）与可执行验证计划**。对于长篇调研报告，采用**双轨交付**：输出完整 Markdown Artifact / 工作区文档的同时，**必须在对话框内直接呈现结构化的核心重点摘要**。

---

## 目录地址与结构

### 安装目录地址

- **推荐（Antigravity 全局 Skill 目录，跨所有项目自动生效）**：
  ```text
  ~/.gemini/config/skills/gemini-grok-collab/
  ```
  > 推荐使用 Antigravity 原生全局目录 `~/.gemini/config/skills/`，而非 `~/.agents/skills/`：这样可以避免 Grok CLI 在运行过程中反过来加载本 Skill，防止上下文污染与自递归调用。

- **可选（单项目级 Skill 目录，仅对当前仓库生效）**：
  ```text
  <your-project>/.agents/skills/gemini-grok-collab/
  ```

### 目录结构

```text
gemini-grok-collab/
├── SKILL.md                      # Antigravity Skill 主指令与协同 SOP
├── README.md                     # 安装、配置与使用文档
├── .gitignore                    # 防止误提交凭据与缓存文件
├── scripts/
│   └── grok_bridge.py            # 纯 Python 3 标准库实现的 Cursor/Grok CLI 桥接与防循环控制器
└── references/
    └── prompt-templates.md       # 盲提案、交叉辩论、执行任务单、返工单与整合报告模板
```

---

## 安装与配置方法

### 前置条件

1. 已安装 **Google Antigravity**（IDE / App / CLI）。
2. 已安装 **Python 3.10+**（脚本仅依赖 Python 标准库，无需安装第三方包）。
3. 已安装 **Cursor/Grok CLI**（`grok` 或 `cursor-agent` 在 `PATH` 中可用）。

### 第 1 步：拉取 Skill 到 Antigravity 全局技能目录

```bash
mkdir -p ~/.gemini/config/skills
git clone https://github.com/<your-username>/<your-repo>.git ~/.gemini/config/skills/gemini-grok-collab
```

> 若你的 GitHub 仓库包含多个 Skill，请将本 Skill 目录单独复制到 `~/.gemini/config/skills/gemini-grok-collab/`，确保 `~/.gemini/config/skills/gemini-grok-collab/SKILL.md` 存在。

### 第 2 步：安全配置 Cursor / Grok API Key

**切勿将 API Key 写入 Skill 文件或提交到 GitHub。** 推荐将其保存在独立且权限受限的本地凭据文件中，`grok_bridge.py` 会自动读取：

**Linux / macOS（bash/zsh）**：
```bash
mkdir -p ~/.grok
umask 077
printf 'CURSOR_API_KEY=%s\n' '<你的_CURSOR_API_KEY>' > ~/.grok/cursor_api_key.env
chmod 600 ~/.grok/cursor_api_key.env
```

**Windows（PowerShell）**：
```powershell
New-Item -ItemType Directory -Force -Path "$HOME\.grok" | Out-Null
Set-Content -Path "$HOME\.grok\cursor_api_key.env" -Value "CURSOR_API_KEY=<你的_CURSOR_API_KEY>" -Encoding utf8
```
> Windows 下请使用 `python` 调用 `grok_bridge.py`（脚本内置 UTF-8 编解码与 `grok.exe` / `cursor-agent.exe` 自动探测，无需额外配置即可安全处理中文与数学符号）。

也可以通过环境变量或已登录会话认证（读取优先级从高到低）：
1. 环境变量 `CURSOR_API_KEY`
2. 凭据文件 `~/.grok/cursor_api_key.env`（可通过 `--env-file` 或 `GROK_COLLAB_ENV_FILE` 自定义路径）
3. 环境变量 `XAI_API_KEY` 或已有的 `~/.grok/auth.json` 登录态

### 第 3 步（可选）：自定义默认模型与推理强度

脚本默认使用 `grok-4.7` 与 `high` 推理强度，可通过环境变量全局覆盖，或在调用时传 `--model` / `--effort`：

```bash
export GROK_COLLAB_MODEL="grok-4.7"
export GROK_COLLAB_EFFORT="high"   # 可选: none, minimal, low, medium, high, xhigh, max
```

### 第 4 步：验证安装与连通性

```bash
# 本地配置与路径检查（无需联网）
python3 ~/.gemini/config/skills/gemini-grok-collab/scripts/grok_bridge.py check

# 完整联网自检（向 grok-4.7 high 发送 PONG 探测）
python3 ~/.gemini/config/skills/gemini-grok-collab/scripts/grok_bridge.py check --live
```

返回 `"ok": true` 且 `live_check.result` 为 `"PONG"` 即表示配置成功。

---

## 使用方式

### 新对话直接触发

在 Antigravity 中开启新对话，输入 `/gemini-grok-collab` 或直接用自然语言说明需求，例如：

- **复杂研究路线讨论（触发 Mode B）**：
  > “用 gemini-grok-collab 和 Grok 讨论一下这个问题的技术路线并给出共识、分歧与最优建议”
- **规划 + 执行 + 独立审查（触发 Mode A）**：
  > “用 gemini-grok-collab 规划并交给 Grok 实现这个模块，完成后你来审查”
- **研究到落地全流程（触发 Mode C）**：
  > “用 gemini-grok-collab 先和 Grok 辩论确定最佳方案，我确认后再交给 Grok 实现并由你审查”

### 状态与连通性自检

```bash
python3 ~/.gemini/config/skills/gemini-grok-collab/scripts/grok_bridge.py check --live
```

查看某次协同任务的状态、已用讨论/返工轮次及 Token 消耗：

```bash
python3 ~/.gemini/config/skills/gemini-grok-collab/scripts/grok_bridge.py status \
  --state /path/to/state.json
```

---

## 桥接脚本命令速查

| 子命令 | 用途 | 关键特性 |
| :--- | :--- | :--- |
| `check [--live]` | 检查 CLI 路径、凭据来源与可选联网探活 | 不打印密钥内容 |
| `propose` | Mode B Round 0：独立只读提案 | 创建 `state.json`，强制 `dontAsk` + `--no-plan` + `--no-subagents` + 默认 `--disallowed-tools Fetch`（可 `--allow-fetch` 开启），默认 `--timeout 600`、`--max-turns 10`、`--max-rounds 2`（硬上限 `3`） |
| `debate` | Mode B Round 1..K：限轮交叉辩论 | 自动 `-r <session_id>` 复用上下文与缓存；沿用只读与防 `Fetch` 机械护栏；超限或已收敛返回退出码 `3` |
| `exec` | Mode A：实现执行与 `--revision` 定向返工 | `--always-approve` + 安全 `--deny` 护栏；支持 `--worktree`；返工上限默认 `2` 轮 |
| `status` | 汇总协同进度、分轮耗时、会话 ID 与 Token（含 reasoning）统计 | 纯本地只读查询 |

---

## 同步到 GitHub 时的安全提示

- 本目录内 **不包含任何 API Key**，所有凭据独立存放在目录外的 `~/.grok/cursor_api_key.env`。
- 推送到 GitHub 前，建议执行 `git status` 和 `git diff` 确认未包含任何 `.env`、临时 `state.json` 或私钥文件。
