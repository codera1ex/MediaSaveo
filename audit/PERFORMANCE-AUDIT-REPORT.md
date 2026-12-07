# Media Saveo — Performance and Latency Audit Report

**Audit Date:** 2026-12-02  
**Branch:** `feat/terabox-adapter` (HEAD `cf91c4b`)  
**Policy:** No unmeasured speedup percentages or latency guarantees are promised; this report identifies verified structural bottlenecks, redundant I/O, blocking calls, and concurrency limits in the current pipeline.

---

## End-to-End Critical Path Overview

For a typical user link submission (`urls.py` -> `OrchestratorJobService.enqueue_direct_download` -> `processing_worker`), latency breaks down into:
1. **Bot Intake:** Rate limit check + `validate_url()` DNS lookup + `normalize_url()` + optional `pin.it` redirect check + `supersede_user_jobs()` + `try_acquire_user_slot()` + `LPUSH queue:process`.
2. **Worker Processing:** `BRPOP` -> `TwoTierMediaCache.get()` -> Singleflight lock -> Provider extraction & download -> `FFmpegProcessor` probe + remux/transcode -> Telegram Bot API / MTProto upload -> Cleanup.

---

## Findings

### PERF-001: 15-Minute Cache Wipe Eliminates L1/L2 Cache Hit Benefits
- **Severity:** Critical (Latency / Bandwidth Impact)
- **Category:** Cache Misuse
- **File & Line:** [workers/cleanup_worker.py](file:///c:/Users/kshit/fetchium/workers/cleanup_worker.py#L93-L105), [workers/cleanup_worker.py](file:///c:/Users/kshit/fetchium/workers/cleanup_worker.py#L146-L151), [bot/main.py](file:///c:/Users/kshit/fetchium/bot/main.py#L219)
- **Relevant Code Evidence:** `cleanup_worker.py:102-103` runs `await cache_repo.purge_all()` and `await queue.purge_stale_cache_keys()` every 900s; `bot/main.py:219` sets `media_cache = None`.
- **Explanation:** Any repeat URL for TikTok/X/TeraBox/Direct media can only hit the `< 1s` `file_id` cache for at most 15 minutes before `cleanup_worker` deletes all `media_cache` rows and `cache:fileid:*` / `cache:redirect:*` / `cache:discovery:*` Redis keys. Inline mode never checks cache at all.
- **Realistic Impact:** Every repeat request after a 15-minute sweep pays the full upstream extraction + download + FFmpeg + Telegram upload latency and VPS/proxy egress cost instead of a single `send_by_file_id` call.
- **Safe Validation Steps:** Inspect `cleanup_worker.py:102-103` and `bot/main.py:219`.
- **Recommended Solution:** Stop calling `purge_all()` / blanket `purge_stale_cache_keys()` on active caches; rely on Redis TTLs and age-based L2 eviction (`last_hit_at < now - N days`), and wire `TwoTierMediaCache` into `bot/main.py` for inline queries.
- **Dependencies / Risks:** Ensure `is_cache_bypass_url` still excludes volatile-CDN platforms where Telegram `file_id` policy differs, or rely on `StaleFileIdError` invalidation.
- **Status:** Confirmed.

---

### PERF-002: `welcome_banner.jpg` Re-Uploaded From Disk on Every `/start` & Blocking Pre-Response Notifications
- **Severity:** High
- **Category:** Telegram Upload Overhead & Serial Latency
- **File & Line:** [bot/handlers/start_help.py](file:///c:/Users/kshit/fetchium/bot/handlers/start_help.py#L168-L179), [bot/handlers/start_help.py](file:///c:/Users/kshit/fetchium/bot/handlers/start_help.py#L207-L208), [bot/handlers/start_help.py](file:///c:/Users/kshit/fetchium/bot/handlers/start_help.py#L424-L472)
- **Relevant Code Evidence:**
```python
# start_help.py:208
await send_with_flood_guard(_photo_call(FSInputFile(banner_path), cur_caption, cur_markup), ...)
# start_help.py:424-472
await _notify_referrer_credit(...)
...
await send_with_flood_guard(lambda: bot_ref.send_message(chat_id=alert_chat_id, ...))
...
await _dispatch_welcome_response(...)
```
- **Explanation:**
  1. Every `/start`, group mention, or group join opens `bot/assets/welcome_banner.jpg` from disk and uploads the JPEG bytes via multipart HTTP POST instead of caching the Telegram `photo[-1].file_id` returned on the first send.
  2. `handle_start` awaits `_notify_referrer_credit()`, the `admin_alert` DM (including up to 2–3s flood retry wait!), and `send_optional_sticker()` sequentially **before** sending the welcome banner to the user.
- **Realistic Impact:** Increases `/start` perceived latency by multiple Telegram API RTTs + multipart image upload overhead, and consumes redundant outbound bandwidth during viral referral spikes.
- **Safe Validation Steps:** Inspect `handle_start()` (`lines 424-472`) and `_send_welcome_card()` (`lines 200-215`).
- **Recommended Solution:** Cache the `welcome_banner.jpg` `file_id` (in Redis or memory, invalidating on `TelegramBadRequest`) and dispatch `admin_alert` + `_notify_referrer_credit` concurrently in background tasks (or `asyncio.gather` after sending `/start`).
- **Dependencies / Risks:** None; keep `FSInputFile` fallback if cached `file_id` expires or bot token changes.
- **Status:** Confirmed.

---

### PERF-003: `AdminRepository.get_stats_24h()` Performs 12 Sequential SQL Round-Trips & Telemetry Runs Blocking `rglob`
- **Severity:** Medium
- **Category:** Inefficient Database Queries & Event-Loop Blocking
- **File & Line:** [database/repositories/admin_repo.py](file:///c:/Users/kshit/fetchium/database/repositories/admin_repo.py#L19-L73), [bot/services/system_telemetry.py](file:///c:/Users/kshit/fetchium/bot/services/system_telemetry.py#L152-L203), [bot/services/system_telemetry.py](file:///c:/Users/kshit/fetchium/bot/services/system_telemetry.py#L242)
- **Relevant Code Evidence:**
  - `admin_repo.py:23-59`: 12 sequential `await session.scalar(...)` statements inside one `AsyncSession`.
  - `system_telemetry.py:152-161, 242`: `read_disk_storage()` executes `_dir_size_bytes()` synchronously using `Path.rglob("*")` + `.stat()` on the `aiogram` event loop inside `collect_system_telemetry()`. Also `collect_system_telemetry()` issues a live `bot.get_me()` API call every `/admin` / `Refresh` click (`line 220`).
- **Explanation:** On remote PostgreSQL (such as Neon pooler documented in `deploy/systemd/README.md`), 12 sequential queries accumulate 12x network RTT per `/admin` or `Refresh` press. Meanwhile `rglob("*")` blocks the bot's asyncio loop if many temp workspaces exist.
- **Realistic Impact:** Slow `/admin` / `adm:stats` / `adm:groups` UI rendering and brief event-loop stalls during high temp directory counts.
- **Safe Validation Steps:** Count `await session.scalar` calls in `admin_repo.py:23-59` (12 calls) and inspect `read_disk_storage()` call site at `system_telemetry.py:242`.
- **Recommended Solution:** Combine the counts/sums into 2–3 consolidated aggregate SQL queries (using `func.count().filter(...)` in PostgreSQL) and offload `read_disk_storage()` via `await asyncio.to_thread(read_disk_storage, temp_root)`.
- **Dependencies / Risks:** Ensure `FILTER (WHERE ...)` or `CASE WHEN` syntax remains compatible with SQLite if unit tests query `AdminRepository` against SQLite (`CASE` works in both PG and SQLite).
- **Status:** Confirmed.

---

### PERF-004: `TeraboxProvider.download()` Resolves All Folder File `dlink`s and Tears Down HTTP Clients Between Phases
- **Severity:** Medium
- **Category:** Unnecessary Network Requests
- **File & Line:** [core/providers/terabox_provider.py](file:///c:/Users/kshit/fetchium/core/providers/terabox_provider.py#L1277-L1341), [core/providers/terabox_provider.py](file:///c:/Users/kshit/fetchium/core/providers/terabox_provider.py#L1422-L1436), [core/providers/terabox_provider.py](file:///c:/Users/kshit/fetchium/core/providers/terabox_provider.py#L1592-L1598)
- **Relevant Code Evidence:** `TeraboxProvider.download()` invokes `self.discover(request.source_url, max_items=25)` inside an ephemeral `_create_managed_client()` context manager, resolving `dlink` for all up to 25 files via `/share/list` + `/share/download` + `/share/streaming`, then closes the client and opens a second `_create_managed_client()` for streaming item 0.
- **Realistic Impact:** Multiplies HTTP round-trips on multi-file TeraBox shares, increases discovery latency, and increases likelihood of hitting TeraBox `400141` rate/verification checks.
- **Safe Validation Steps:** Trace `terabox_provider.py:1422-1444` -> `1295-1300`.
- **Recommended Solution:** When `download()` invokes discovery in `direct_mode`, pass a target selector so only the needed entry's `dlink` is resolved, and reuse a pooled/shared proxy-configured `httpx.AsyncClient` across discovery and download.
- **Status:** Confirmed.

---

### PERF-005: `YtDlpAdapter` Unnecessary `inspect_ytdlp_js_capabilities()` `shutil.which` + `find_spec` Checks on Every Call
- **Severity:** Low
- **Category:** Repeated Per-Request Overhead
- **File & Line:** [core/providers/ytdlp_adapter.py](file:///c:/Users/kshit/fetchium/core/providers/ytdlp_adapter.py#L199-L212), [core/providers/ytdlp_adapter.py](file:///c:/Users/kshit/fetchium/core/providers/ytdlp_adapter.py#L741), [core/security/cookies.py](file:///c:/Users/kshit/fetchium/core/security/cookies.py#L102)
- **Explanation:** `_base_ydl_opts()` runs `inspect_operator_cookies()` (which reads and parses `cookies.txt` from disk synchronously) and `inspect_ytdlp_js_capabilities()` (4x `shutil.which()` PATH scans + `importlib.util.find_spec`) on *every* `discover()` and `download()` attempt (including retries).
- **Realistic Impact:** Minor disk/stat overhead per request; `cookies.txt` parsing on the event loop before `to_thread` could stall briefly on slow disks.
- **Recommended Solution:** Cache `inspect_ytdlp_js_capabilities()` (static per process) and cache `cookies.txt` validation by `(path, mtime_ns, size)`.
- **Status:** Confirmed.

---

### PERF-006: Serial Progress Pub/Sub Edits, Synchronous `openpyxl` Workbook Generation, and Uncached Chromium Cold Starts
- **Severity:** Medium
- **Category:** Concurrency / CPU & Memory Bottlenecks
- **File & Line:** [bot/main.py](file:///c:/Users/kshit/fetchium/bot/main.py#L111-L128), [bot/handlers/admin.py](file:///c:/Users/kshit/fetchium/bot/handlers/admin.py#L989), [core/providers/browser_adapter.py](file:///c:/Users/kshit/fetchium/core/providers/browser_adapter.py#L144-L157)
- **Explanation:**
  1. `_progress_listener` awaits `edit_message_text` sequentially on the single Pub/Sub reader loop.
  2. `adm:groups_export` runs `build_groups_excel_workbook()` synchronously on the event loop; for tens of thousands of groups, `openpyxl` XML serialization can block updates for seconds.
  3. `BrowserDiscoveryAdapter` cold-launches a full Chromium process on every job instead of reusing a persistent browser process with isolated `new_context()` tabs (when enabled).
- **Recommended Solution:** Dispatch Telegram edits asynchronously off the Pub/Sub read loop, wrap `build_groups_excel_workbook()` in `asyncio.to_thread()`, and reuse a long-lived Chromium browser instance with periodic context recycling inside `browser_worker`.
- **Status:** Confirmed.

---

### PERF-007: `MediaCacheRepository.get_entry()` Performs Write `UPDATE` on Every L2 Cache Read & Synchronous `os.utime` / `disk_usage` Checks
- **Severity:** Low
- **Category:** Database Write Amplification
- **File & Line:** [database/repositories/cache_repo.py](file:///c:/Users/kshit/fetchium/database/repositories/cache_repo.py#L27-L37)
- **Explanation:** Every L2 cache hit runs an immediate `UPDATE media_cache SET hit_count = hit_count + 1` + `COMMIT`.
- **Realistic Impact:** Adds an extra write transaction on L2 cache hits (mitigated whenever L1 Redis hits first — once BUG-001 is fixed).
- **Recommended Solution:** Offload `hit_count` increment to a background task or batch via Redis counters.
- **Status:** Confirmed.
