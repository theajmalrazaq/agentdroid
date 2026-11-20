---
name: agentdroid
description: General-purpose silent Android computer for AI agents (Redroid + Artemis Accessibility Helper + InputDaemon + Rust agentdroid-fast engine). One-shot compound workflows with capture/variable interpolation, conditional self-healing (wait-any, if-visible), zero-screenshot IME-filtered perception, and direct MCP/CLI control without writing wrapper scripts.
---

# AgentDroid (`agentdroid`) Skill

`agentdroid` provides a root-privileged, silent Android device backed by a native Rust accelerator (`agentdroid-fast`) for sub-millisecond XML parsing, ADB SmartSocket transport, and persistent socket input/hierarchy IPC.

---

## HARD OPERATING RULES (NON-NEGOTIABLE)

1. **ONE-SHOT DIRECT EXECUTION — TRANSLATE NATURAL LANGUAGE TO 1 COMPOUND CALL**
   - **FORBIDDEN**: Splitting tasks into multiple LLM turns (e.g. running App A in turn 1, probing in turn 2, running App B in turn 3). Never ping-pong `dump -> tap -> dump -> type`.
   - **MANDATORY**: When the user describes ANY workflow in plain English (e.g. "Check Maps for route, calculate in Calculator, and save in Markor note"), compile the ENTIRE sequence of apps into **ONE SINGLE `mobile_run_workflow(...)` call** using `launch:`, `capture:`, `{{var}}`, `fill:`, `click:`.
   - **LIVE WATCH WINDOW**: If the user asks to see/watch the phone or says "open watch window", pass `"watch": true` inside `mobile_run_workflow(...)` — DO NOT run bash `agentdroid watch` separately.
   - **MCP primary:** `mobile_run_workflow(...)` with ordered `do=[...]` steps chaining apps via `launch:<pkg>`, `capture:<var>=<regex>`, `{{var}}`, and `click:`.
   - **CLI primary:** `agentdroid -d "..." -d "..."`.

2. **SINGLE-CALL CROSS-APP FLOW (`capture:` + `{{var}}` + `if-visible:`)**
   - **CROSS-APP WORKFLOWS (Read X from App A → Write X into App B)**: Execute in **ONE compound call** using `-d "capture:<var>=<regex>"` (or `capture-all:`) + `{{var}}` substitution into later `append:` / `type:` / `fill:` steps (`0` mid-task LLM turns).
   - **SELF-HEALING BRANCHES**: Use `-d "wait-any:<expected>|<popup>"` and `-d "if-visible:<needle>-><step>"` so dialogs, onboarding, and redirects resolve inline without extra turns.
   - **DEEP LINKS FIRST**: Prefer `--locked-app <pkg> --open-url "<uri>"` when navigating to known destinations/files.

3. **ZERO REDUNDANT SCREENSHOTS (`screenshots = 0` by default)**
   - **FORBIDDEN**: Calling `screenshot`, `adb screencap`, `agentdroid ui screenshot`, `view_type="screenshot"`, or `--screenshot` to read text, menus, forms, lists, routes, notifications, or verify actions.
   - **MANDATORY**: Read `ui_summary` / `agentdroid ui dump --json` (`~5 ms`, IME keyboard keys filtered automatically; `full_text` preserved on long/editable nodes).
   - **WEBVIEW / DYNAMIC SCREENS**: If `ui dump` shows only status bar items or loading containers (`element_count <= 7`), **NEVER panic-screenshot**. Wait via `-d "wait-any:<expected>|<fallback>"` or `-d "wait-gone:<spinner>"`.
   - **ONLY TWO ALLOWED EXCEPTIONS**: (a) after settling, `ui dump` exposes zero readable/actionable nodes (pure Canvas/OpenGL/game surface), OR (b) the user explicitly asked for an image artifact.

4. **PRECISE TARGETING**
   - `click:` ranks `clickable` / `editable` elements ahead of passive labels/containers.
   - Disambiguate cleanly with `btn:<label>`, `edit:<label>`, `exact:<label>`, `id:<res_id>`, or `#<index>`.

5. **HEADLESS REDROID INVARIANTS**
   - **NO HARDWARE GPS**: Headless Redroid has no GPS receiver (`"Your location"` stalls). Supply explicit origins/addresses when apps require location.
   - **NO DUPLICATE `--watch` WINDOWS**: Check `pgrep -f "scrcpy.*$SERIAL"` first; if `agentdroid watch` is already running, pass `--headless` so the active overlay streams cleanly without spawning duplicate windows.

6. **TEXT ENTRY & KEYBOARD**
   - `-d "append:<text>"` jumps to EOF before appending (safe for notes/documents, UTF-8, and multiline text); `-d "type:<text>"` replaces text.
   - Pass `-d "hide-keyboard"` if a soft keyboard occludes lower UI elements.

7. **DYNAMIC APP RESOLUTION PROTOCOL (INSTALLED, UNINSTALLED & DEFAULT UTILITIES)**
   - **Zero Shell Package Hunting**: Never burn tokens looping raw ADB commands (`pm list packages | grep ...`). App discovery is native: `mobile_diagnose()` reports `installed_apps` in ~25 ms; CLI uses `agentdroid app list --json`.
   - **Handling Uninstalled Apps Dynamically**:
     - **One-Shot Install via F-Droid**: Pass `install: ["fdroid:<name_or_query>"]` in `mobile_run_workflow(...)` or run `agentdroid app install fdroid:<name>` (downloads, verifies, installs, auto-grants permissions).
     - **Direct APK URL**: Pass `install: ["https://example.com/app.apk"]` or local APK file path.
     - **Web / Intent Fallback**: If no APK exists, open mobile web app or URI directly via `open_url: "https://..."`.
   - **Default Redroid Utilities Reference**:
     - **Google Maps / Navigation**: `us.spotco.maps` (GMaps WV wrapper). Intent: `--launch us.spotco.maps --open-url "https://www.google.com/maps/dir/<Origin>/<Destination>"`.
     - **Calculator**: `org.fossify.math`. Keypad: `#btn_0`..`#btn_9`, `#btn_plus`, `#btn_minus`, `#btn_multiply`, `#btn_divide`, `#btn_equals`, result text in `#result` or `capture:<var>=([0-9.,]+)`.
     - **Notes & Markdown**: `net.gsantner.markor` (Markor). FAB `#fab_add_new_item` -> file name `#new_file_dialog__name` -> `hide-keyboard` -> `click:OK` -> editor `#document__fragment__edit__highlighting_editor` -> save `#action_save` -> preview `#action_preview`.
     - **Web Browser**: `de.baumann.browser` (FOSS Browser).
     - **Media Player**: `org.videolan.vlc` (VLC).

---

## Supported `--do` & `mobile_action_burst` Verbs

- `click:<#idx|btn:#N|edit:#N|btn:X|edit:X|exact:X|id:X|text>`
- `fill:<selector>=<text>` / `type:<text>` / `append:<text>`
- `wait-text:<text>[@sec]` / `wait-any:<a|b|c>[@sec]` / `wait-gone:<text>[@sec]` / `wait-stable[@sec]` / `wait-change[@sec]`
- `if-visible:<needle>-><verb:arg>` / `if-missing:<needle>-><verb:arg>`
- `capture:<var>=<regex>` / `capture:<var>@<selector>=<regex>` / `capture:<selector>-><var>=<regex>` / `capture-all:<var>=<regex>` *(inject via `{{var}}`)*
- `open-url:<uri>` / `launch:<pkg>` / `shell:<cmd>`
- `scroll:down|up|left|right` / `scroll-to:<text>` *(scales dynamically to screen resolution)*
- `key:HOME|BACK|ENTER|TAB|ESCAPE` / `hide-keyboard` / `dismiss`
- `tap:x,y` / `tap_pct:x%,y%` / `sleep:<seconds>`

---

## One-Shot Multi-App Compound Execution Example (Maps ➔ Calculator ➔ Markor)

Translate any multi-app user request into **ONE SINGLE MCP CALL**:

```json
// One-shot execution of: "Check route in Maps, calculate fuel in Calculator, save note in Markor"
mobile_run_workflow({
  "watch": true,
  "launch": "de.baumann.browser",
  "open_url": "https://www.google.com/maps/dir/Islamabad/Lahore",
  "do": [
    "wait-any:Driving Mode|Stay on web|No apps@15",
    "if-visible:No apps->key:BACK",
    "if-visible:Stay on web->click:Stay on web",
    "wait-any:Driving Mode|4h|3h@10",
    "capture:duration=(?:Driving Mode\\s*)?(\\d+\\s*(?:h|hr|min)\\s*\\d*\\s*m?)",
    "launch:org.fossify.math",
    "wait-text:result@5",
    "click:btn_3", "click:btn_8", "click:btn_0",
    "click:btn_divide", "click:btn_1", "click:btn_5",
    "click:btn_multiply", "click:btn_2", "click:btn_8", "click:btn_0",
    "click:btn_equals",
    "capture:fuel@result=([0-9.,]+)",
    "launch:net.gsantner.markor",
    "wait-text:fab_add_new_item@5",
    "click:fab_add_new_item",
    "fill:new_file_dialog__name=Roadtrip_Plan",
    "hide-keyboard",
    "click:OK",
    "wait-text:document__fragment__edit__highlighting_editor@5",
    "fill:document__fragment__edit__highlighting_editor=# Roadtrip Plan\\n\\n- Route: Islamabad to Lahore\\n- Duration: {{duration}}\\n- Fuel: {{fuel}} PKR",
    "click:action_save",
    "click:action_preview",
    "wait-stable"
  ]
})
```

## One-Shot Cross-App Compound Execution Example (Google Maps ➔ Markor Note)

```bash
# Execute in ONE shot: read travel duration from Maps and save directly into a new Markor note
agentdroid run --headless \
  --launch "de.baumann.browser" \
  --open-url "https://www.google.com/maps/dir/Faisalabad/Lahore" \
  -d "wait-any:Driving Mode|Stay on web|No apps@15" \
  -d "if-visible:No apps->key:BACK" \
  -d "if-visible:Stay on web->click:Stay on web" \
  -d "wait-any:Driving Mode|2h|Route@10" \
  -d "capture:duration=(?:Driving Mode\\s*)?(\\d+\\s*(?:h|hr|min)\\s*\\d*\\s*m?)" \
  -d "launch:net.gsantner.markor" \
  -d "click:fab_add_new_item" \
  -d "fill:new_file_dialog__name=faisalabad_lahore_trip" \
  -d "hide-keyboard" \
  -d "click:OK" \
  -d "fill:document__fragment__edit__highlighting_editor=Faisalabad to Lahore: {{duration}} via M-3 Motorway" \
  -d "click:action_save" \
  -d "click:action_preview" \
  -d "wait-stable" \
  --clean-after \
  --json
```
