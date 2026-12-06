# AgentDroid Review and Integration Roadmap

Dec 5, 2026 · @Ajmal Razaq

## Verdict

AgentDroid's core bets are the same bets the 2025–2026 research converged on: script-style execution instead of one LLM call per tap, accessibility-first observation, and a native fast path. What separates it from the top systems is not speed plumbing but three missing layers: **verified actions**, **compiled experience reuse**, and **deterministic CLI-first routing**. Add those, plus a public benchmark run, and it can credibly claim best-in-class on tokens per task and seconds per task.

- **Already aligned with SOTA:** `mobile_codemode` is a script-based agent in the AutoDroid-V2 sense (one generated program drives many screens). The Rust worker + Artemis + InputDaemon removes the per-action `adb`/`uiautomator` spawn that most open-source agents still pay.
- **Biggest gap — reliability:** Minitap's ablations attribute +7 to +15 points on AndroidWorld to verified execution alone, and +9 to a loop watchdog. Your roadmap's `ui_changed` flag is the start of this, not the whole of it.
- **Biggest gap — efficiency:** compiled-skill and trace-reuse papers report 82–87.5% of steps replayed without the model and 1.2–1.9× faster runs. App Cards today store only resource ids.
- **Biggest gap — proof:** there is no benchmark number yet. "Fastest and most token-efficient" needs AndroidWorld success rate reported next to tokens, LLM calls and wall time per task.

One correction to the roadmap's priorities: deterministic helpers (`intent`, `setting`, `device_info`) belong in P0, not P1. PhoneHarness found mixed CLI + GUI routing beat GUI-only settings by 12.9 points, and these helpers are also the cheapest token win you have.

## Architecture review

The architecture is sound; the roadmap items are right but several are scoped too narrowly to reach state-of-the-art reliability.

### Review of the proposed P0–P2 items

| Item | Verdict | What to change |
| --- | --- | --- |
| DeviceProfile probe | Keep, top priority | Cache the profile on disk keyed by serial + `ro.build.fingerprint`, so reconnects skip the probe. Also record: Artemis service enabled, display ids, IME package, SDK level for `SET_TEXT` quirks. |
| Per-serial isolation | Keep | Make `serial` a required field on every NDJSON request to `agentdroid-fast`. Use `adb forward tcp:0 ...` to get a free host port per device instead of fixed 23244/23245 on the host side. |
| Token compaction | Keep, widen | Make the compact line format the **default** inside codemode (agents read it); keep full JSON only for the CLI `--json` path. |
| `ui_changed` flag | Upgrade | Turn it into verified actions: `fill()` reads the field back and compares text; `click()` accepts `expect=` (text, id or package) and returns pass/fail. Minitap's text-input verification is exactly this. |
| `dump(diff=True)` | Keep | Key nodes by a stable signature (res-id + class + index path) so `#id` refs survive across dumps; the agent can then `click("#12")` without re-reading. |
| `intent` / `setting` / `device_info` | Promote to P0 | Add `dismiss_popups()` here too. These replace whole GUI paths with one call. |
| App Cards 2.0 | Upgrade | Shortcuts must store a precondition (screen signature) and per-step checks, or stale macros fail silently after app updates (REBASE). See "compiled skills" below. |
| SoM vision fallback | Keep, reorder | Try two cheaper channels first: WebView DOM via DevTools socket, and Flutter semantics (exposed when an accessibility service is on). Vision last. |
| Virtual display | Keep as P2 | Proven by scrcpy `--new-display`. Watch IME placement, apps that refuse secondary displays, and a11y windows per display (API 30+). |

### Gaps not on the roadmap

- **Event-driven settle detection.** Artemis can stream `TYPE_WINDOW_CONTENT_CHANGED` / `WINDOW_STATE_CHANGED` events. Waiting for "no events for 150–300 ms" replaces fixed sleeps and polling dumps — likely your largest remaining latency win.
- **Loop / stall watchdog.** Detect repeated (screen signature, action) pairs inside a codemode run and raise a structured `StallError` with the last two diffs, so the agent changes strategy instead of burning steps.
- **Screen-content injection guard.** Notification text and web pages can carry instructions. Mark text that came from the device as data in tool output, and keep `--safe` blocking shell and install calls triggered mid-run.
- **Benchmark harness.** No AndroidWorld adapter exists yet; without it there is no evidence for the speed and token claims.

## Research findings that matter

The papers below are the ones whose results translate directly into AgentDroid features; on-device VLM inference work (NPU prefill, KV reuse) is left out because AgentDroid drives a cloud model through MCP.

| Paper | Key result | What AgentDroid should take |
| --- | --- | --- |
| [Minitap mobile-use](https://arxiv.org/abs/2602.07787v1) (Feb 2026) | 100% on all 116 AndroidWorld tasks; single-agent baseline 64%; verified execution +7 pts (later +15), watchdog/meta-cognition +9; 31 s average per task | Verified `fill`/`click`, cycle detection, structured failure output |
| [AgentProg](https://arxiv.org/abs/2512.10371v1) (Dec 2025) | 78.0% AndroidWorld, 68.4% on long-horizon AW-Extend vs 36.8% UI-TARS; dynamic context \~9k tokens | Codemode scripts as the context: persist declared variables, prune history by program step, keep a belief state checked against the screen |
| [AutoDroid-V2](https://arxiv.org/abs/2412.18116) (MobiSys 2025) | Script-based agent beats step-wise on success with lower latency and tokens | Validates `mobile_codemode`; add per-app "UI docs" the agent reads before writing a script |
| [PhoneHarness](https://arxiv.org/abs/2606.14832) (Jun 2026) | Mixed CLI + GUI + tool routing: 75.0% pass, +12.9 pts over the best non-harness setting | Deterministic-first routing: `intent`, `setting`, `content query`, `dumpsys` before any tap |
| [DroidTool / self-generating tool actions](https://arxiv.org/pdf/2609.06792) (Sep 2026) | Agents auto-propose, implement, verify and repair app-specific tools; better success and efficiency on 3 benchmarks | Let the agent promote a verified codemode snippet into a named per-app tool |
| [PhoneCLI](https://deeplearn.org/arxiv/832672/phonecli:-from-app-interfaces-to-callable-commands-for-mobile-agents) (Sep 2026) | Offline exploration compiles each app screen into one deterministic "go to screen" command; fewer steps and tokens on AndroidLab and AndroidWorld | `phone.goto("settings.display")` from a recorded navigation map in App Cards |
| [SkillDroid](https://arxiv.org/html/2604.14872v1) (Apr 2026) | Compiled skills replayed via accessibility; success rises 87% → 91% with use while the LLM baseline drops 80% → 44% | Match incoming task to a stored skill and replay without the model |
| [Trace reuse: Reuse, Rewrite, or Reject](https://arxiv.org/pdf/2610.31712) (Oct 2026) | 82.0–87.5% of steps reused, 1.2–1.9× faster, validated on 4 real phones | Per-step evidence check before replaying each stored step |
| [REBASE](https://arxiv.org/pdf/2609.32130) (Sep 2026) | Stale experience fails silently after app updates; accessibility-subtree diffs repair most failing steps | Store the subtree around each shortcut target; on mismatch, diff and re-bind instead of failing |
| [A11y-Compressor](https://aclanthology.org/2026.acl-srw.50.pdf) (ACL SRW 2026) | Compressed a11y observation uses \~22% of the tokens of a linearized tree, with higher success | Modal detection (hide background nodes behind dialogs) + redundancy removal in `xml_ui.rs` |
| [AppAgentX](https://arxiv.org/abs/2503.02268v2) (2025) | Evolves high-level actions from repeated low-level sequences | Mine run logs for repeated sequences and suggest shortcuts |
| [MobileExplorer](https://arxiv.org/html/2605.26546v1) (May 2026) | Exploration during model thinking time cuts steps and latency 23% | Optional idle-time prefetch: dump likely next screens while the agent is reasoning |

The common thread: the fastest agents stop calling the model for things that are already known (navigation, repeated flows, verification). Token savings from compact dumps are real but second-order next to skipping whole LLM turns.

## GitHub repos to study or integrate

Because AgentDroid is zero-dependency, the right move for most of these is to port the idea, not import the code; only scrcpy, AndroidWorld and OmniParser are worth wiring in directly, and OmniParser only as an optional out-of-process plugin.

| Repo | What it is | Take from it | Mode |
| --- | --- | --- | --- |
| [minitap-ai/mobile-use](https://github.com/minitap-ai/mobile-use) (Apache-2.0) | Multi-agent system, first to 100% on AndroidWorld | Its executor's post-action verification and cycle detection logic | Port idea |
| [MobileLLM/AgentProg](https://arxiv.org/abs/2512.10371v1) | Program-guided context management, belief state | Variable persistence and step-ID history retrieval for long codemode runs | Port idea |
| [MobileLLM/AutoDroid-V2](https://arxiv.org/html/2412.18116v3) | Script-based agent + auto-generated UI documentation per app | Format of per-app UI docs; feed App Cards into the codemode prompt | Port idea |
| [mobile-next/mobile-mcp](https://github.com/mobile-next/mobile-mcp) | Most-used mobile MCP server: a11y-first, screenshot fallback, iOS + Android, logs and crash tools | Your main head-to-head competitor; benchmark against it | Compare |
| [droidrun/mobilerun](https://pypi.org/project/mobilerun/) (MIT) | Portal accessibility app, app cards, vision and reasoning modes, multi-device | Compare App Cards formats; their Portal is the closest analog to Artemis | Compare |
| [Genymobile/scrcpy](https://github.com/Genymobile/scrcpy/releases/tag/v4.0) (Apache-2.0) | Mirroring + control via an `app_process` server; virtual displays since v3.0, resizable "flex" displays in v4.0 | Its server code for creating virtual displays and injecting input into a display id | Reuse code |
| [google-research/android\_world](https://benchmarklist.com/benchmarks/androidworld/) | 116-task benchmark | Write an AgentDroid adapter; this is how you prove the claim | Integrate |
| [microsoft/OmniParser](https://github.com/microsoft/OmniParser) | Screenshot to interactable elements; detector v3 is MIT-licensed | Optional vision plugin for Canvas/game UIs; keep out of core because of model weights and Python deps | Optional plugin |
| [srmorete/mobile-device-mcp](https://github.com/srmorete/mobile-device-mcp) | Multi-device MCP with per-device sequential base ports | Simple port-allocation scheme for per-serial isolation | Port idea |

Two integrations deserve special mention because nobody in the table does them well:

- **WebView DOM via Chrome DevTools Protocol.** Debuggable WebViews expose a `webview_devtools_remote_<pid>` abstract socket. `adb forward tcp:0 localabstract:...` plus a small CDP client in Rust gives a real DOM for hybrid apps — far better than vision for WebView screens. Only works where the app enables WebView debugging, so it is a fallback tier, not a default.
- **`content` and `cmd` providers as data tools.** `content query` (contacts, calendar, SMS where permitted), `cmd notification`, `cmd package`, `dumpsys activity top` answer many "read" tasks without opening any app.

## Revised roadmap

Build the benchmark adapter first, then ship in four phases; every phase is measured against the same AndroidWorld run so each change shows its effect on success, tokens and seconds.

### P0 — Transport, routing, measurement

| # | Work item | Files | Expected effect |
| --- | --- | --- | --- |
| 1 | AndroidWorld adapter + metrics log (success, tokens in/out, LLM calls, wall time, device actions per task) | new `bench/`, `mcp.py` | Baseline numbers; everything else is judged against them |
| 2 | DeviceProfile probe, cached by serial + build fingerprint | `adb.py`, `helper.py`, `ipc.rs` | Stock non-root phones work; zero probe cost on reconnect |
| 3 | Per-serial isolation: required `serial` field, `tcp:0` forwards, per-serial caches | `rust_bridge.py`, `ipc.rs`, `daemon.py` | Parallel devices; parallel benchmark shards |
| 4 | Deterministic helpers: `intent`, `setting`, `device_info`, `content_query`, `dismiss_popups` | `codemode.py`, `engine.py`, `security.py` | Whole GUI paths become one call (PhoneHarness-style routing) |
| 5 | Event-driven settle wait from Artemis accessibility events | Artemis APK, `ipc.rs`, `engine.py` | Removes fixed sleeps and polling dumps |
| 6 | Unicode text chain: `SET_TEXT` → clipboard paste → chunked `input text` | `helper.py`, InputDaemon | Fewer silent text failures |

### P1 — Verified, compact control loop

| # | Work item | Files | Expected effect |
| --- | --- | --- | --- |
| 7 | Verified actions: `fill` read-back, `click(expect=...)`, `ui_changed`, structured failure | `codemode.py`, `engine.py` | Largest reliability gain in the literature (+7 to +15 pts) |
| 8 | Stable `#id` refs + `dump(diff=True)` + compact line format as codemode default | `xml_ui.rs`, `engine.py` | Multi-screen runs re-read only what changed |
| 9 | Modal-aware compression: hide nodes behind dialogs/sheets, drop decorative containers | `xml_ui.rs` | Toward the \~22% token ratio reported by A11y-Compressor |
| 10 | Stall watchdog: repeated (screen signature, action) raises `StallError` with last diffs | `codemode.py` | Stops step-burning loops (+9 pts in Minitap's ablation) |

### P2 — Compiled experience

| # | Work item | Files | Expected effect |
| --- | --- | --- | --- |
| 11 | App Cards 2.0: `tips[]`, navigation map (screen signature → path), `shortcuts{}` with preconditions and per-step checks | `app_cards.py` | Agent reads one card instead of exploring |
| 12 | `phone.goto(screen)` from the navigation map | `codemode.py` | PhoneCLI-style one-call navigation |
| 13 | Skill compiler: a successful codemode script with parameters becomes a named per-app skill; replay with per-step evidence checks; fall back to the model on mismatch | `app_cards.py`, `pipeline.py` | Repeat tasks skip the model (SkillDroid, trace reuse) |
| 14 | Subtree-diff re-binding when a stored step no longer matches | `xml_ui.rs`, `app_cards.py` | Skills survive app updates (REBASE) |

### P3 — Coverage fallbacks and background runs

| # | Work item | Files | Expected effect |
| --- | --- | --- | --- |
| 15 | WebView DOM tier via DevTools socket | new `cdp.rs`, `engine.py` | Hybrid apps without vision |
| 16 | SoM screenshot fallback, triggered only on near-empty trees or 2 stalls | `engine.py`, Artemis (draw boxes on-device to stay dependency-free) | Canvas, games, Flutter without semantics |
| 17 | Virtual display background mode, borrowing scrcpy's display-creation code | `adb.py`, InputDaemon, `watcher.py` | Automation without taking over the user's screen |
| 18 | Optional OmniParser plugin, out of process | separate package | Hard visual cases, opt-in only |

Items 1, 4, 5 and 7 are the shortest path to a headline result: they hit reliability and latency at once and need no new research.

## Proving best-in-world

Accuracy at the top of AndroidWorld is saturated (Minitap reports 100%; several systems are above 85%), so AgentDroid should compete on **cost to reach high success**: tokens, LLM calls and seconds per solved task, at a fixed model.

- **Primary benchmark:** AndroidWorld, all 116 tasks, pass@1. Report success rate together with median and p90 of tokens per task, LLM calls per task and wall-clock seconds per task. Minitap's 31 s average per task is a useful public reference point for speed.
- **Fair comparison:** run mobile-mcp and Mobilerun with the same model and the same emulator image; publish trajectories and the harness so others can reproduce.
- **Second benchmark:** PhoneHarness Bench (124 scored tasks across CLI, GUI and tool workflows) to show the value of deterministic routing.
- **Long-horizon check:** AgentProg's AW-Extend tasks, where most agents degrade sharply; this is where codemode plus persisted variables should shine.
- **Repeat-run metric:** run each task twice and report second-run tokens and time. This is the number compiled skills move, and few competitors report it.
- **Real devices:** at least one stock non-root physical phone in the results, since that is the gap P0 closes.

A single chart of success rate against tokens per task for each system, at the same model, is the exhibit that makes the claim.

## Sources

- [Minitap mobile-use paper](https://arxiv.org/abs/2602.07787v1) · [NeurIPS 2026 version](https://neurips.cc/virtual/2026/168196) · [repo](https://github.com/minitap-ai/mobile-use)
- [AgentProg](https://arxiv.org/abs/2512.10371v1)
- [AutoDroid-V2](https://arxiv.org/abs/2412.18116)
- [PhoneHarness](https://arxiv.org/abs/2606.14832) · [project page](https://phoneharness.github.io/)
- [Self-generating tool actions (DroidTool)](https://arxiv.org/pdf/2609.06792)
- [PhoneCLI](https://deeplearn.org/arxiv/832672/phonecli:-from-app-interfaces-to-callable-commands-for-mobile-agents)
- [SkillDroid](https://arxiv.org/html/2604.14872v1)
- [Reuse, Rewrite, or Reject](https://arxiv.org/pdf/2610.31712)
- [REBASE](https://arxiv.org/pdf/2609.32130)
- [A11y-Compressor](https://aclanthology.org/2026.acl-srw.50.pdf)
- [AppAgentX](https://arxiv.org/abs/2503.02268v2)
- [MobileExplorer](https://arxiv.org/html/2605.26546v1)
- [mobile-next/mobile-mcp](https://github.com/mobile-next/mobile-mcp)
- [Mobilerun (Droidrun)](https://pypi.org/project/mobilerun/)
- [scrcpy v4.0 release](https://github.com/Genymobile/scrcpy/releases/tag/v4.0) · [virtual display docs](https://sources.debian.org/src/scrcpy/3.3.4-1/doc/virtual_display.md)
- [OmniParser](https://github.com/microsoft/OmniParser) · [V2 model card](https://huggingface.co/microsoft/omniparser-v2.0)
- [srmorete/mobile-device-mcp](https://github.com/srmorete/mobile-device-mcp)
- [AndroidWorld leaderboard snapshot](https://benchmarklist.com/benchmarks/androidworld/)
