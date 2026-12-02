# AgentDroid

**A local-first, 1-tool Android computer for AI coding agents.**

Built on [Redroid](https://github.com/remote-android/redroid-doc) (Dockerized Android), [Google Artemis](https://github.com/google/artemis) Accessibility Helper, an in-process `/dev/uinput` daemon (`InputDaemon`), and a Rust IPC accelerator (`agentdroid-fast`).

![AgentDroid running on local Redroid](docs/demo.gif)

---

## Why AgentDroid

- **1-Tool Code Mode (`mobile_codemode`):** Exposes a single MCP tool where your coding agent writes Python (`phone.*` SDK with `if/else`, loops, and regexes). Intermediate UI dumps stay in sandbox memory — cutting tool-schema overhead by ~92% and eliminating multi-turn round-trips.
- **Zero Extra API Keys:** Your existing coding agent (Claude Code, Antigravity `agy`, Codex, Cursor, Windsurf) is the brain. Everything runs locally on `127.0.0.1:5555`.
- **Sub-50 ms UI Perception:** Rust `agentdroid-fast` + Artemis reads structured accessibility trees in **6–41 ms** (vs `132–383 ms` for `adb uiautomator dump` or `500–2,000 ms` for screenshot + MLLM).
- **Spatial Selectors & App Cards:** Target unseen forms without screenshots (`edit:below:ROLL NO.`, `btn:right-of:Total`, `above:`, `left-of:`, `near:`) and auto-cache per-package `resource_id` maps.
- **Human-in-the-Loop Handoff:** `phone.wait_for_human()` unlocks live `scrcpy` for CAPTCHA/2FA/manual login, notifies the desktop, and auto-resumes the script when cleared.

---

## How AgentDroid Compares

| Capability | **AgentDroid** | `phone-harness` (YC F26) | DroidRun | AppAgent / MobileAgent |
|---|---|---|---|---|
| **Android UI Perception** | Rust `agentdroid-fast` + Artemis IPC | `adb uiautomator dump` + `screencap` OCR | Accessibility API | Screenshots (+ grid / frame diff) |
| **Measured UI Dump Latency** *(Redroid `127.0.0.1:5555`)* | **6.34–41.54 ms** median | **132.63–383.68 ms** (`uiautomator dump`) | — | ~500–2,000 ms (encode + MLLM) |
| **Agent Interface** | **1-tool MCP (`mobile_codemode`)** + CLI | Python heredoc CLI + Cloud MCP | Multi-tool framework | Multi-step MLLM loop |
| **Spatial Selectors** | ✅ `below:`, `above:`, `left-of:`, `right-of:`, `near:` | ❌ | ❌ | ❌ |
| **CAPTCHA / 2FA Handoff** | ✅ `phone.wait_for_human()` | ❌ | ❌ | ❌ |
| **App-Card Selector Cache** | ✅ Per-package `resource_id` cache | ❌ | ❌ | ❌ |
| **Local-First (No Cloud Keys)** | ✅ Headless Redroid + Docker | Local ADB / iOS or Cloud | Partial (cloud LLM) | ❌ Requires cloud MLLM |
| **iOS Support** | ❌ Android only | ✅ macOS iPhone Mirroring + Cloud | ❌ | ❌ |
| **License** | Apache-2.0 | MIT | Open-source | Open-source |

---

## Observed Task Results

Measured live on local Redroid (`127.0.0.1:5555`, 1080×2400 @ 440 DPI). Zero-shot rows include `agy` CLI turn latency; direct `mobile_codemode` MCP rows measure device execution time inside an active agent session:

| Task Prompt | Mode | Time | Tokens Used | Steps / Turns | Result |
|---|---|---:|---:|---:|---|
| *"Calculate 327 × 48 - 159 in Calculator"* | Native `agy -p` headless MCP | 36.62 s | 24,186 | 1 turn | ✅ `15,537` |
| *"Set phone font size to maximum"* (`SC11_002`) | `agy --resume` + Code Mode (`verify_task`) | 91.04 s | 91,844 | 2 steps | ✅ `font_scale=1.3` |
| *"Switch phone to dark mode"* (`SC09_002`) | `agy --resume` + Code Mode (`verify_task`) | 67.89 s | 65,580 | 2 steps | ✅ `night mode: yes` |
| *"Calculate 327 × 48 - 159 in Calculator"* (`SC06_003`) | `agy --resume` + Code Mode (`verify_task`) | 59.14 s | 77,380 | 3 steps | ✅ `15537` |
| *"Check current battery % and Wi-Fi status"* (`SC09_001`) | `agy --resume` + Code Mode (`verify_task`) | 84.07 s | 76,643 | 2 steps | ⚠️ Answered (`25%`, `Wi-Fi Off`)* |
| *10-task multi-app suite (Settings, Clock, Markor, Math, Calendar, Tasks, Broccoli, Audio)* | Direct `mobile_codemode` MCP | 17.41 s *(1.74 s/task)* | 1-tool MCP | 33 steps | ✅ **10 / 10 (100%)** |
| *25-task multi-app suite across 16 Android apps* | Direct `mobile_codemode` MCP | 32.38 s *(1.30 s/task)* | 1-tool MCP | 55 steps | ✅ **24 / 25 (96%)** |

*\*`SC09_001` answered accurately on device state, but failed PhoneHarness's trace check for PhoneHarness-specific tool names (`get_battery_status`, `get_wifi_info`).*

---

## Architecture

```
AI Coding Agents (Claude Code · Antigravity · Codex · Cursor · Windsurf)
                              │  MCP stdio (mobile_codemode) or CLI
                              ▼
AgentDroid Runtime (Python sandbox + Rust agentdroid-fast)
                              │  ADB SmartSocket (127.0.0.1:5555)
                              ▼
Redroid Container (Android 11)
  ├── InputDaemon (:18889)            ── direct /dev/uinput injection
  └── Artemis Accessibility (:23244)  ── compact IME-filtered UI tree
```

---

## Quick Start

**Requirements:** Linux (`x86_64` / `aarch64`) with `binder` & `ashmem`, Docker + Compose, `adb`, Python 3.10+. Optional: `scrcpy` (for `--watch`), Rust/Cargo (for `agentdroid-fast`).

### 1. Install & Boot

```bash
curl -fsSL https://raw.githubusercontent.com/theajmalrazaq/agentdroid/v0.3.0/install.sh | bash -s -- --yes
agentdroid up
agentdroid doctor
```

Or paste this into your AI coding agent:

```text
Set up AgentDroid:
1. If `which agentdroid` is missing, run: curl -fsSL https://raw.githubusercontent.com/theajmalrazaq/agentdroid/v0.3.0/install.sh | bash -s -- --yes
2. Run `agentdroid up`, `agentdroid mcp --install`, `agentdroid setup --agents-only`, and `agentdroid doctor`.
3. Report status when green.
```

### 2. Connect Your Agent

```bash
agentdroid mcp --install --agent claude        # Claude Code / Desktop
agentdroid mcp --install --agent antigravity   # Antigravity (agy)
agentdroid mcp --install --agent cursor        # Cursor
agentdroid mcp --install --agent codex         # OpenAI Codex CLI
agentdroid setup --agents-only                 # Sync skills & rules (incl. Windsurf)
```

Pass `--full-tools` to `agentdroid mcp` if you need legacy individual MCP tools instead of 1-tool Code Mode.

---

## Code Mode SDK (`phone`) & CLI

Inside `mobile_codemode(code=..., watch=False, clean_after=True)` (`re`, `json`, `math`, `time` pre-injected):

```python
phone.launch("org.fossify.math")
phone.wait_any(["btn_1", "btn_equals"], timeout=6)
for b in ["btn_1", "btn_2", "btn_multiply", "btn_4", "btn_equals"]:
    phone.click(f"#{b}")
return {"answer": phone.capture(r"([0-9.,]+)", selector="#result")}
```

- **Navigation & Actions:** `phone.launch(pkg)`, `phone.open_url(url, pkg=None)`, `phone.click(sel)`, `phone.tap(x, y)`, `phone.swipe(x1, y1, x2, y2)`, `phone.fill(sel, text)`, `phone.type(text)`, `phone.scroll(dir)`, `phone.scroll_to(text)`, `phone.key(name)`, `phone.hide_keyboard()`
- **Perception & Waiting:** `phone.dump()`, `phone.wait_any(patterns)`, `phone.wait_text(text)`, `phone.wait_gone(text)`, `phone.wait_stable()`, `phone.capture(regex, selector=None)`, `phone.wait_for_human(reason=..., until_text=..., until_gone=...)`
- **Device & State:** `phone.install(src)`, `phone.apps()`, `phone.app_cards()`, `phone.clipboard(text=None)`, `phone.notifications()`, `phone.clean()`

**Common CLI commands:**

```bash
agentdroid up | down | doctor | watch
agentdroid app install fdroid:net.gsantner.markor
agentdroid ui dump --json
agentdroid --headless --safe --launch org.fossify.math -d "click:#btn_4" -d "click:#btn_plus" -d "click:#btn_2" -d "click:#btn_equals" --assert-text "6" --json
```

---

## Security Model

- **Localhost-Only ADB:** Container binds strictly to `127.0.0.1:5555`.
- **Safe Mode (`--safe` / `AGENTDROID_SAFE_MODE=1`):** Blocks arbitrary root ADB shell access, enforces `--shell-allowlist`, and rejects shell chaining metacharacters.
- **HTTPS + SHA-256 Verification:** Rejects `http://` APK URLs, caches downloads with SHA-256 sidecars, and verifies `ArtemisAccessibilityHelper.apk` against `helper_manifest.json` on startup.

---

## License & Credits

Licensed under [Apache License 2.0](LICENSE) (see [NOTICE](NOTICE)).

- **[Redroid](https://github.com/remote-android/redroid-doc)** — Containerized Android runtime.
- **[Google Artemis](https://github.com/google/artemis)** — Accessibility Helper APK (Apache-2.0, Copyright Google LLC).

**Disclaimer:** AgentDroid is an independent open-source project and is not affiliated with, endorsed by, or sponsored by Google LLC.
