# Active-Session Auto-Binding & Multi-Project Concurrency Design

## 1. Design Principles

1. **Zero Manual Folder Binding (`project_roots`)**: Users configure 1..N parent project root directories once. Child project directories are discovered automatically (shallow 1–2 level scan, no business source code read).
2. **Pure Intent Alignment Role**: The frontend sidecar is solely responsible for multi-turn human intent clarification (`L → R → V`). No clipboard scraping or error-log auto-injection on attach.
3. **True Multi-Project & Multi-Session Concurrency**: Multiple projects—and multiple parallel sessions inside the same project—can run LRV turns, hold unsent UI drafts, and dispatch backend agents simultaneously with zero cross-session interference.
4. **Attach / Detach Hot-Plug**: Stay detached and unobtrusive while auto-following focus; attach on demand for multi-turn alignment; hand off cleanly (direct adapter dispatch or anchored `Ctrl+V` without Enter) and auto-detach.

---

## 2. Host Session Identity & 3-Layer Auto-Discovery

Each active external task is tracked as a `HostSessionRef` in `HostSessionRegistry`:

- `binding_key` (priority order):
  1. `host_app:host_session_id` (Layer 1/2 — distinguishes parallel sessions in the same project)
  2. `host_app:workspace_path:hwnd` (Layer 3 — distinguishes parallel windows of the same project)
  3. `workspace_path` (fallback)
- `host_app`: `antigravity | codex | claude_code | zcode | vscode | terminal | browser | unknown`
- `workspace_path` & `project_name`
- `session_id`: 1-to-1 mapped Intent Front session (isolated ledger, messages, runs; same-project sessions share project rule files)
- `target_hwnd` & `target_title`: per-session anchored window handle (never a global scalar!)
- `attached`: `bool` (`detached` by default; `attached` when actively aligning)

### 3 Discovery Layers

| Layer | Signal | Data Provided |
| --- | --- | --- |
| **Layer 1 (Explicit Heartbeat)** | `POST /v1/intent-front/host/focus` from Hooks / IDE plugin | `host_app`, `host_session_id`, `workspace_path`, `session_title`, optional `target_hwnd` |
| **Layer 2 (Local Session Watch)** | Lightweight mtime scan of `.codex/collab_sessions.json` / `.agents/LIVE_PULSE.md` inside discovered projects | Active project + native session/thread hint |
| **Layer 3 (Foreground Window Match)** | Win32 foreground window (`process_name + window_title + hwnd`) matched against `project_roots` index | `host_app`, `workspace_path`, `target_hwnd`, `target_title` |

---

## 3. Four-Layer Concurrency Isolation

1. **Backend Registry & Session Isolation**:
   - `HostSessionRegistry` guards all in-memory state and atomic `host_sessions.json` persistence with a `threading.RLock` (safe across Win32 listener thread + asyncio event loop).
   - `IntentFrontService` runs each `session_id` with its own `asyncio.Lock`, `turns[sid]` task, `subscribers[sid]` queues, and isolated backend workspace `backend/<session_id>/...`.
   - `twin_vault` credential reads serialize via an `asyncio.Lock` (or short-TTL in-memory cache) to prevent concurrent `.kdbx` file contention when 2 LRV turns fire together.
2. **Frontend Multi-Session UI State Isolation**:
   - Maintain `Map<session_id, { draftText, tab, scrollTop, unread, lrvBusy, backendStatus }>`.
   - Switching between Project A and Project B preserves unsent drafts, scroll positions, and active tabs with zero bleed.
   - Subscribe to global pool SSE `GET /v1/intent-front/host/events` so background completions/redline blocks on Project A immediately light up an unread/status badge on Project A's pill while working in Project B.
3. **Per-Session Target Window Anchoring (Anti-Cross-Paste)**:
   - Injecting Session A's brief checks Session A's own `target_hwnd` (`IsWindow` + title still matches Session A's project/host). If closed or switched to another project, refuse blind paste and safely fall back to clipboard copy + warning toast.
4. **Focus-Follow vs. Alignment Pinning**:
   - `Detached` (or empty input + idle): automatically follows foreground active session.
   - `Attached` (typing or active LRV alignment): auto-pins to the current session so switching to a browser/doc window never hijacks the conversation; auto-unpins after handoff or when the user manually clicks another pill / unlocks pin.

---

## 4. Windows High-DPI Capsule Visibility Fix

- Query the DPI-consistent visible desktop work area via Win32 `SystemParametersInfoW(SPI_GETWORKAREA)` (and DPI-awareness / `GetDpiForSystem` scaling) instead of mixing raw physical screen widths with logical window coordinates.
- Clamp capsule coordinates strictly inside `[work_left, work_right - width - 16]` and `[work_top + 16, work_bottom - height - 16]`, and print actual placed bounds on startup for diagnostics.
