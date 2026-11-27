# AgentDroid (`agentdroid`) — AI Agent Operating Rules

**Code Mode (`mobile_codemode`) is the single primary execution path.** Write one Python snippet against the `phone` SDK instead of multi-turn tool calls, bash scripts, or `agentdroid ai`.

1. **CALL `mobile_codemode` FIRST — ZERO PRE-FLIGHT PROBING**
   - **FORBIDDEN**: Reading `agentdroid/*.py`, running `ping`, `which`, `pgrep`, `curl`, or manual `adb`/`agentdroid-fast` dumps before calling `mobile_codemode`.
   - **WATCH MODE & HUMAN HANDOFF**: Pass `watch=True` inside `mobile_codemode(...)` (`re`, `json`, `math`, `time` are pre-injected—never `import`). Batch multi-screen flows into 1–2 Python loops, never return raw `d["elements"]` (summarize in Python), and use 1-indexed `#1` (never `#0`). For CAPTCHA/Turnstile/2FA/manual login, call `phone.wait_for_human(reason=..., until_text=..., until_gone=..., timeout=90)` to unlock `scrcpy` for the user and resume (or leave it interactive if still waiting).
   - **ZERO SCREENSHOTS**: Read UI via `phone.dump()` / `phone.wait_any()` (`~5 ms`, IME-filtered).

2. **TARGETING & UNSEEN APPS**
   - Selectors: `#idx`, `#res_id`, `id:res_id`, `btn:Text`, `edit:Text`, `exact:OK`.
   - Spatial selectors for unseen forms: `edit:below:ROLL NO.`, `btn:right-of:Total`, `above:`, `left-of:`, `near:`.
   - Dynamic discovery: `phone.app_cards()`, `phone.apps()`, `phone.install("fdroid:<name>")`.
   - Default apps:
     - **Maps:** `de.baumann.browser` + `https://www.google.com/maps/dir/<Origin>/<Destination>` (`if_visible("No apps", "key:BACK")`, `if_visible("Stay on web", "click:Stay on web")`, wait on `4h|3h|5h|hr|min`).
     - **Calculator:** `org.fossify.math` (`btn_0`..`btn_9`, `btn_equals`, `phone.capture(r"([0-9.,]+)", selector="result")`).
     - **Markor:** `net.gsantner.markor` (`fab_add_new_item` → `new_file_dialog__name` → `hide_keyboard()` → `OK` → `document__fragment__edit__highlighting_editor` → `action_save` → `action_preview`).
