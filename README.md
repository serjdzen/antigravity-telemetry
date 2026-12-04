# ⚡ Antigravity Telemetry

[![Python 3.9+](https://img.shields.io/badge/python-3.9+-blue.svg)](https://www.python.org/downloads/)
[![Antigravity 2.0](https://img.shields.io/badge/Google-Antigravity%202.0-4285F4.svg)]()
[![OpenAI Codex CLI](https://img.shields.io/badge/OpenAI-Codex%20CLI-10a37f.svg)]()
[![macOS SwiftBar](https://img.shields.io/badge/macOS-SwiftBar-orange.svg)](https://github.com/swiftbar/SwiftBar)
[![1-Click Switcher](https://img.shields.io/badge/macOS-1--Click%20Account%20Switcher-purple.svg)]()
[![Privacy: 100% Local](https://img.shields.io/badge/privacy-100%25%20Local--First-success.svg)]()
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

> **Multi-account quota monitor, 1-click macOS account switcher, and unified local token/context analytics for Google Antigravity 2.0 and OpenAI Codex CLI.**  
> Track live 5-hour and 7-day quota pools in the macOS Menu Bar, switch Antigravity accounts in one click without Keychain popup storms, and audit real AI agent token burn across both **Antigravity** and **OpenAI Codex** in an instant Liquid Glass Dashboard.

---

## 📌 What Problem Does It Solve?

| Developer Pain Point | How Antigravity Telemetry Solves It |
|---|---|
| **Multi-account quota blind spot** — IDE UI only shows the active profile and hides the true 7-day weekly cooldown pool, while naive 5-minute polling blasts all accounts from one IP. | **Live Quota Bar (`antigravity-quota-bar/`)** uses **low-noise staggered polling** (active profile via local IPC; at most 1 due inactive profile per 5m tick with 45–75m random TTL, live cached countdowns, `.token_cache.json`), plus an **Account Archive** pool (0 network requests), displaying both **5h** and **7d** pools with MRU rotation in SwiftBar and the web dashboard. |
| **Painful account switching & macOS Keychain popup storms** when rotating profiles in Antigravity 2.0. | **Native Account Switcher (`account_switcher/`)** updates `gemini/antigravity` Keychain without `-A`, validates OAuth pre-flight, guards active streaming via `transcript.jsonl` recency, snapshots local 7d quotas, and relaunches `Antigravity 2.app` cleanly (**0 Keychain dialogs**). |
| **Hidden token burn across multiple AI agents** — long ReAct sessions expand quadratically ($\sim O(N^2)$) across both Antigravity and Codex CLI. | **Unified Local Token Analytics (`token_analytics/`)** scans local Antigravity (`brain/`) and OpenAI Codex CLI (`~/.codex/sessions/`) logs with **zero Codex OAuth**, showing combined & per-agent KPIs, charts, and Top-20 heaviest sessions. |
| **Headless Linux VPS agents hitting limits silently** during cron or background runs. | **Server Watchdog (`server-watchdog/`)** monitors both **`agy` CLI** and **OpenAI Codex CLI** (`wham/usage`) quotas on headless servers and sends Telegram alerts at $\le 20\%$ and $\le 5\%$. |

---

## 🧠 Why It Matters: The $O(N^2)$ ReAct Context Trap

Developers actively building with **Google Antigravity 2.0** and **OpenAI Codex CLI** regularly hit two hidden bottlenecks:

1. **The ReAct Context Explosion ($\sim O(N^2)$):**  
   Autonomous AI coding agents transmit the *entire accumulated session history*—system prompts, MCP tool schemas, tool outputs, terminal logs, and reasoning chains—on every step $N$:
   $$\text{Context}_N = \text{System Prompt} + \text{MCP Schema} + \sum_{i=1}^{N-1}\text{Step}_i + \text{Step}_N$$
   A single 2,000–3,500-step session can consume **hundreds of millions to billions of cumulative context tokens**, draining a 7-day quota pool in hours.
2. **User Prompts vs. Model Calls (`~x11.4` Multiplier):**  
   Antigravity Telemetry separates your actual typing (**User Prompts**, genuine Enter keypresses) from internal agentic operations (**Model API Calls**), exposing the real **~x11.4 agentic multiplier** (often spiking to x16–x18 with subagents and heavy MCP setups).

---

## 🏗 Architecture Overview

```text
                                 Antigravity Telemetry
                                           │
       ┌───────────────────┬───────────────┴───────────────┬───────────────────┐
       ▼                   ▼                               ▼                   ▼
[1. Live Quota Bar]  [2. Account Switcher]       [3. Token Analytics]   [4. Server Watchdog]
(antigravity-        (account_switcher/)         (token_analytics/)     (server-watchdog/)
 quota-bar/)               │                               │                   │
       │             • Antigravity 2.0 macOS     • Antigravity brain/    • AGY + Codex CLI Monitor
• Staggered Poll &   • Keychain (no -A flag)     • Codex CLI sessions/   • Telegram Alerts
  Archive (0-ping)   • Pre-flight OAuth Check    • Isolated Caches         (≤20% & ≤5%)
• OAuth Token Cache  • Transcript Stream Guard   • Native API Counters   • Cron-Ready Daemon
• 5h & 7d Pools      • SwiftBar / Dashboard      • Combined + Per-Agent
• MRU + Local IPC      / CLI (--switch)            KPIs & Top-20
```

---

## 🖥 Key Components

### 1. ⚡ Live Quota Bar & SwiftBar Widget (`antigravity-quota-bar/`)

- **Low-Noise Staggered Polling & OAuth Token Cache:** Avoids synchronized multi-account bursts from a single IP. In the 5-minute background SwiftBar cycle, the active IDE profile is read via local Language Server IPC (0 external calls while the IDE is open), and **at most 1** due inactive account is refreshed per tick (randomized **45–75m TTL**) while remaining inactive accounts serve live-ticking cached countdowns (`recalculate_cached_model`). Manual refreshes (`--dashboard` Refresh / CLI) stagger inactive queries (`max_workers=2`, `0.4–1.2s` jitter), and `.token_cache.json` (`0600`) caches OAuth access tokens (~50m) with automatic single-retry refresh on HTTP `401`.
- **Account Archive (Zero-Ping Pool):** Secondary profiles can be moved to an archived pool with **0 network, OAuth, or IPC requests** across background, manual, and CLI runs, and are completely hidden from SwiftBar while retaining editable notes and 1-click restore (queued for the next cycle without an immediate ping).
- **Dual Limits, Local IPC & Resilient Pro Fallback:** Reads live 5-hour and 7-day quota pools for **Gemini** and **Claude** via Google Cloud Code endpoints and deterministic local Language Server IPC (`~/.gemini/antigravity/daemon/hub_*.json` with live PID check), handling omitted `remainingFraction` with future `resetTime` as `0%`, blending cached Gemini pools on partial timeouts, and carrying forward/snapshotting 7-day weekly quotas across profile switches.
- **Antigravity 2.0 Active Account & MRU Rotation:** Detects the active profile via `app_storage.json` (`agy.onboarding.lastLoginUsername`), pins it first, and orders remaining profiles by Most Recently Used (`last_used_at`).
- **Menu Hygiene:** Shortens `@gmail.com` suffixes in the SwiftBar dropdown while preserving full emails for identity, supports custom profile notes, and lets you hide/show secondary accounts from the menu bar.
- **Zero Background Overhead & Anti-Freeze:** `socket.setdefaulttimeout(8)`, graceful cache fallback (`recalculate_cached_model`), and `sys.dont_write_bytecode = True` to prevent `[?]` SwiftBar artifacts.

#### Menu Bar Preview (SwiftBar):
```text
✨ 94% · 4h 7m
─────────────────────────────────────────────
user1 (Active)
   5h:  [████████]  94%  (4h 7m)
   7d:  [████████]  99%  (6d 23h)
user2 (Pro through May 31)
   5h:  [░░░░░░░░]   5%  (1h 23m)
   7d:  [███████░]  84%  (6d 15h)
user3
   5h:  [████████] 100%  (4h 59m)
   7d:  [░░░░░░░░]   0%  (2d 1h)  <-- 7-day cooldown highlighted
─────────────────────────────────────────────
🔄 Refresh Now
➕ Add Account...
🌐 Open Liquid Glass Dashboard
```

---

### 2. 🔄 Native 1-Click Account Switcher (`account_switcher/`)

Built specifically for **Antigravity 2.0 on macOS** with full safety guards and rollback support:
- **Zero Keychain Dialog Storms:** Updates `service="gemini", account="antigravity"` via `/usr/bin/security` strictly without `-A` (matching the IDE's own `go-keyring` contract).
- **Safe Transaction Pipeline:** Runs pre-flight OAuth token refresh, guards against interrupting active responses via `transcript.jsonl` recency (`--force` or interactive override dialog), snapshots active 7-day quotas, updates `app_storage.json` + removes `credential-user-scope` (leaving dead `state.vscdb` untouched), and cleanly relaunches `Antigravity 2.app` while waiting for a fresh `daemon/hub_*.json`.
- **Switch Anywhere:** Click an inactive profile in SwiftBar (with native AppleScript confirmation), click **Make Active** in the Liquid Glass Dashboard (`POST /api/switch` + modal), or run CLI `check_quota.py --switch <email>` (`--dry-run` supported).

---

### 3. 🪟 Liquid Glass Dashboard

An instant local web dashboard (`127.0.0.1:51122`, with standalone `dashboard.html` snapshot fallback):
- **Account Cards (2x3 Grid) & Archive · Out-of-Ping Section:** Side-by-side 5h & 7d gauges for Gemini and Claude, custom notes, SwiftBar visibility toggles, archive toggle (`📦`), account add/remove, and 1-click profile switching. Archived profiles sit in a compact **Archive · Out-of-Ping** section below the active grid with note editing, `↩ Restore to Ping`, and delete (no quota bars or accidental 1-click switch).
- **Unified Device Token Analytics:**
  - **Agent Provider Switcher:** Toggle seamlessly between **`All Agents`**, **`Antigravity`**, and **`Codex`**.
  - **Combined & Split KPIs:** In `All Agents` mode, primary KPI cards display combined totals alongside `AGY · Codex` breakdowns.
  - **Interactive Dual Y-Axis Chart:** Cumulative ReAct Context (billions, right axis) vs. User Prompts, Model Calls, Model Output, Thinking CoT, and Unique Tokens (left axis), with presets (`All Time`, `12M`, `6M`, `3M`, `1M`), granularity (`Month` / `Week` / `Day`), and custom date range selectors.
  - **Top-20 Heaviest Sessions:** Filterable by `All`, `Active on Disk`, or `Deleted from UI`, showing `AGY` / `Codex` badges, project tags, user prompts, steps, unique tokens, and cumulative context.

---

### 4. 📊 Unified Local Token & Context Analytics (`token_analytics/`)

- **Multi-Agent Local Scanners (Zero Network / Zero Codex OAuth):**
  - **Antigravity (`core/scanner.py`):** Parses `~/.gemini/antigravity/brain/<id>/.system_generated/logs/transcript*.jsonl` and `conversation_summaries.db` (project & title metadata).
  - **OpenAI Codex CLI (`core/codex_scanner.py`):** Recursively parses `~/.codex/sessions/**/*.jsonl` and `archived_sessions/**/*.jsonl`, reading native `event_msg: token_count` events (`input_tokens`, `output_tokens`, `reasoning_output_tokens`) with `total_token_usage` deduplication, skips base64 `input_image` blobs in tool outputs, filters system XML wrappers from `user_prompts`, and tracks subagent sessions (`user_prompts = 0`, full token/call accounting).
- **Isolated Incremental Caches:** `data/sessions_cache.json` (Antigravity) and `data/codex_sessions_cache.json` (Codex) store `(mtime, size)` fingerprints and retain deleted sessions (`deleted_from_disk: True`) without cross-contamination.
- **Background Sync (`sync_cache.py`):** SwiftBar starts an asynchronous sync when `antigravity_token_analysis.json` is missing or at least five minutes old. The file contains `all` and `by_provider` totals.
- **CLI Audit Engine (`report.py`):** Supports `--provider [all|antigravity|codex]`, `--period [month|week|day]`, `--top`, and `--limit`.

---

### 5. 🤖 Headless Server Quota Watchdog (`server-watchdog/`)

For developers running autonomous AI agents, cron jobs, or headless coding workflows on remote Linux servers / VPS:
- **Unified AGY & Codex CLI Quota Inspector:** Monitors both the `agy` binary (`agy --quota --json`) and local **OpenAI Codex CLI** (`wham/usage`) sliding 5-hour and 7-day limits in headless environments.
- **Proactive Telegram Notifications:**
  - ⚠️ **Warning Alert:** Triggered at $\le 20\%$ remaining capacity with exact reset countdown (combined or per-provider).
  - 🚨 **Critical Alert:** Triggered at $\le 5\%$ to avoid sudden pipeline disruptions.
  - ✅ **Recovery Notification:** Dispatched independently per provider when quotas return to normal ($> 20\%$).
- **Anti-Spam State Tracking:** State is preserved in `.agy_quota_state.json` to prevent repetitive messaging across scheduled cron executions.
- **Cron-Ready:** Seamless 1-line setup in `crontab` for automated 3-hour polling.

---

## 🚀 Quick Start

### 💻 Platform Compatibility & Prerequisites
- **Cross-Platform (Windows, macOS, Linux):**
  - **Python 3.9+** (Standard library only for Quota Bar & Dashboard; optional `tabulate` and `tokenizers` for deep analytics).
  - All core features run natively across Windows (PowerShell/CMD), Linux, and macOS:
    - Multi-account OAuth pairing: `python antigravity-quota-bar/check_quota.py --add`
    - Live terminal quota tables: `python antigravity-quota-bar/check_quota.py`
    - Liquid Glass Web Dashboard: `python antigravity-quota-bar/check_quota.py --dashboard` (opens in your default browser)
    - Historical Token & Context Analytics: `python token_analytics/report.py`
- **macOS Exclusive Feature:**
  - **[SwiftBar](https://swiftbar.app/)** menu bar widget (`antigravity_bar.1m.py`) is designed specifically for the native macOS Menu Bar:
    ```bash
    brew install --cask swiftbar
    ```
    *(Or download directly from [swiftbar.app](https://swiftbar.app/) or [GitHub Releases](https://github.com/swiftbar/SwiftBar/releases))*

### 1. Clone & Setup
```bash
git clone https://github.com/serjdzen/antigravity-telemetry.git
cd antigravity-telemetry
```

Install optional dependencies for deep token analytics (CLI tables and BPE tokenizer):
```bash
pip install -r requirements.txt
# Or manually:
pip install tabulate tokenizers
```

### 2. Connect Your Google Accounts
To authorize an Antigravity account via official Google OAuth:
```bash
python3 antigravity-quota-bar/check_quota.py --add
```
A local server will temporarily listen on port `51121`, open Google's OAuth consent screen in your default browser, capture the refresh token, and securely save it to `antigravity-quota-bar/accounts.json` (which is `.gitignore`d). Repeat for all your Google accounts.

### 3. Check Live Quotas via CLI
```bash
python3 antigravity-quota-bar/check_quota.py
```

### 4. Open Liquid Glass Dashboard
```bash
python3 antigravity-quota-bar/check_quota.py --dashboard
```

### 5. Switch Active Antigravity Account (macOS)
```bash
# Dry-run simulation (no files or IDE processes touched)
python3 antigravity-quota-bar/check_quota.py --switch user@example.com --dry-run

# Live switch (or click any inactive profile in SwiftBar / Dashboard)
python3 antigravity-quota-bar/check_quota.py --switch user@example.com
```

### 6. Install SwiftBar Menu Bar Widget
[SwiftBar](https://swiftbar.app/) is an open-source macOS utility that displays shell script output directly in your macOS Menu Bar.

**Option A: Set Plugin Folder directly (Recommended)**
1. Launch SwiftBar.
2. In SwiftBar's initial setup prompt (or via `Preferences` ⌘, → `Set Plugin Directory...`), select:
   ```text
   /path/to/antigravity-telemetry/antigravity-quota-bar/plugins
   ```
3. The live quota widget will immediately appear in your macOS status bar.

**Option B: Symlink into your existing SwiftBar directory**
If you already maintain a centralized SwiftBar plugins directory:
```bash
ln -s "/path/to/antigravity-telemetry/antigravity-quota-bar/plugins/antigravity_bar.1m.py" ~/path/to/your/swiftbar/plugins/
```

**Quota refresh**

SwiftBar and the local dashboard refresh every minute. While Antigravity is open, they read the active account's live quotas from its local Language Server via IPC (inter-process communication). When Antigravity is closed, they show cached quotas and refresh due accounts through Google Cloud. The last active account takes priority when due, and background cloud polling waits at least five minutes between due-account requests.

### 7. Run Unified Historical Token Analytics (Antigravity + Codex)
Generate a full breakdown of token consumption across local Antigravity and OpenAI Codex CLI sessions:
```bash
python3 token_analytics/report.py --period month
```

Options:
```bash
# Filter by provider: all (default), antigravity, or codex
python3 token_analytics/report.py --provider codex --period month

# Weekly ISO aggregation
python3 token_analytics/report.py --period week --limit 12

# Daily breakdown
python3 token_analytics/report.py --period day --limit 30

# Inspect the 20 heaviest sessions across agents
python3 token_analytics/report.py --top 20

# Export structured JSON data (unified all + by_provider)
python3 token_analytics/sync_cache.py
```

### 8. Run Headless Server Watchdog (Optional)
On remote Linux servers running `agy` CLI agents:
```bash
cd server-watchdog
cp .env.example .env
# Edit .env with your TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID

# Check current balances:
python3 agy_quota_watchdog.py --status

# Test Telegram alert:
python3 agy_quota_watchdog.py --test-alert
```

---

## 💡 Token Hygiene & Best Practices

Based on empirical data from hundreds of analyzed developer sessions:

1. **Beware the $O(N^2)$ ReAct Loop:**  
   Because the agent sends the entire dialogue on every step, a 2,000-step conversation consumes exponentially more quota than forty 50-step conversations.
2. **Rotate Chats Frequently:**  
   Once a subtask, refactoring phase, or feature milestone is reached, start a **new clean chat**. Pass architectural state forward via artifacts or files (e.g. `walkthrough.md`, `memory-bank`), not by keeping a single conversation open for weeks.
3. **Curate MCP Tool Definitions:**  
   Every enabled MCP tool injects its JSON schema into the system prompt on *every single API invocation*. Disable unused MCP servers to save thousands of tokens per prompt.

---

## 🔒 Security & Privacy

- **100% Local-First:** No accounts, prompts, or session logs are ever transmitted to third-party servers. Antigravity quota checks talk directly to official Google Cloud endpoints (`cloudcode-pa.googleapis.com` / `daily-cloudcode-pa.googleapis.com`), while **OpenAI Codex CLI analytics operates 100% offline** by reading local `~/.codex/sessions/` JSONL files without touching Codex OAuth credentials.
- **No Secret Leakage:** `accounts.json`, `.quota_cache.json`, `.token_cache.json` (`0600` private permissions), session caches, and generated dashboards are strictly ignored by `.gitignore`. A safe [accounts.example.json](antigravity-quota-bar/accounts.example.json) is provided as a reference.

---

## 📄 License

This project is licensed under the [MIT License](LICENSE).
