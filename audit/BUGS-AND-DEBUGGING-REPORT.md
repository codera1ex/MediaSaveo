# Media Saveo — Bugs and Debugging Report

**Audit Date:** 2026-12-02  
**Branch:** `feat/terabox-adapter` (HEAD `cf91c4b`)  
**Scope:** Runtime exceptions, async/concurrency hazards, state bugs, queue deadlocks, leaks, and broken feature flows — including bugs hidden beneath passing mocked unit/integration tests.

---

## Findings

### BUG-001: `cleanup_worker.py` Unconditionally Wipes All `media_cache` DB Rows and Redis Caches Every 15 Minutes
- **Severity:** Critical
- **Category:** State Management / Cache Destruction
- **File & Line:** [workers/cleanup_worker.py](file:///c:/Users/kshit/fetchium/workers/cleanup_worker.py#L93-L105), [workers/cleanup_worker.py](file:///c:/Users/kshit/fetchium/workers/cleanup_worker.py#L146-L158), [database/repositories/cache_repo.py](file:///c:/Users/kshit/fetchium/database/repositories/cache_repo.py#L97-L102), [core/queue/job_queue.py](file:///c:/Users/kshit/fetchium/core/queue/job_queue.py#L449-L464)
- **Relevant Code Evidence:**
```python
# workers/cleanup_worker.py:93-105
async def purge_orphaned_db_records(...):
    jobs_purged = await job_repo.purge_orphaned_jobs(max_age_seconds=max_age_seconds)
    cache_rows_purged = await cache_repo.purge_all()
    redis_keys_purged = await queue.purge_stale_cache_keys()
    return jobs_purged, cache_rows_purged, redis_keys_purged
```
- **Explanation:** `processing_worker.py` (`enable_cache_persistence=True`) stores Telegram `file_id`s in `TwoTierMediaCache` (`media_cache` + `cache:fileid:*` with 7d TTL), and `direct_mode` / discovery workers store `cache:discovery:*` (15m TTL) and `cache:redirect:*` (1h TTL). Every 900 seconds (`interval_seconds=900`), `cleanup_worker` runs `cache_repo.purge_all()` (`DELETE FROM media_cache`) and `queue.purge_stale_cache_keys()` (`cache:discovery:*`, `cache:redirect:*`, `cache:fileid:*`), wiping 100% of cached entries regardless of age.
- **Realistic Impact:** Completely breaks the `< 1s` `file_id` deduplication cache (`SMART-01`) and redirect/discovery caches every 15 minutes, forcing redundant upstream extractions, downloads, and uploads.
- **Safe Validation Steps:** Inspect `workers/cleanup_worker.py:93-105` vs `workers/processing_worker.py:161-163, 1002-1012` (confirmed by reading `tests/unit/test_zero_retention_purge.py` lineage: zero-retention purge was left active in `cleanup_worker` after cache persistence was re-enabled in `processing_worker`).
- **Recommended Solution:** Remove `cache_repo.purge_all()` and `cache:fileid:*` deletion from `purge_orphaned_db_records()` (or purge only `media_cache` rows unused for >30 days via `last_hit_at`, while letting Redis native TTLs expire `cache:*` keys automatically).
- **Dependencies / Risks:** Update `tests/unit/test_zero_retention_purge.py` expectations if cache retention policy is officially enabled.
- **Status:** Confirmed.

---

### BUG-002: Inline Mode (`@BotUsername <url>`) Is Broken — `media_cache=None` and `bot_username=None` in `bot/main.py`
- **Severity:** High
- **Category:** Broken Feature Flow
- **File & Line:** [bot/main.py](file:///c:/Users/kshit/fetchium/bot/main.py#L219), [bot/main.py](file:///c:/Users/kshit/fetchium/bot/main.py#L288-L302), [bot/handlers/inline.py](file:///c:/Users/kshit/fetchium/bot/handlers/inline.py#L90-L131)
- **Relevant Code Evidence:**
```python
# bot/main.py:219
media_cache = None
...
# bot/main.py:288-302 (note: bot_username is also omitted)
dp = create_dispatcher(
    ...
    media_cache=media_cache,
    ...
)
```
```python
# bot/handlers/inline.py:124
deep_link = f"https://t.me/{bot_username}?start=extract" if bot_username else None
```
- **Explanation:** `bot/main.py` sets `media_cache = None` and never resolves or passes `bot_username` to `create_dispatcher()`. Consequently, `handle_inline_query()` always skips `media_cache.get()` AND never attaches the `"Open Bot to Extract"` deep-link button (`deep_link=None`).
- **Realistic Impact:** Inline Mode cannot serve cached videos/audio/photos and shows a non-actionable `"Open the bot chat..."` message with no button.
- **Safe Validation Steps:** Inspect `bot/main.py:219, 288-302` and `bot/dispatcher.py:28-67`.
- **Recommended Solution:** Construct `TwoTierMediaCache(redis_client=redis_client, repo=MediaCacheRepository(session_factory))` in `bot/main.py`, resolve `bot_username` (or pass `bot` / `resolve_bot_username(inline_query.bot)` inside `inline.py`), and pass `media_cache` into `create_dispatcher()`.
- **Dependencies / Risks:** Requires fixing **BUG-001** first so `media_cache` actually persists across 15m cleanup cycles.
- **Status:** Confirmed.

---

### BUG-003: `ForceJoinMiddleware` Drops Referral Attribution (`ref_<referrer_id>`) & Downgrades Welcome Card on `fj:verify`
- **Severity:** High
- **Category:** Broken Command / Referral Flow
- **File & Line:** [bot/middlewares/force_join.py](file:///c:/Users/kshit/fetchium/bot/middlewares/force_join.py#L66-L96), [bot/handlers/start_help.py](file:///c:/Users/kshit/fetchium/bot/handlers/start_help.py#L574-L609)
- **Relevant Code Evidence:**
```python
# bot/middlewares/force_join.py:78-96
if await force_join.check_membership(bot, user_id):
    return await handler(event, data)
# User is not a member: blocks /start ref_12345 and returns None!
```
```python
# bot/handlers/start_help.py:600-606
await callback.message.edit_text(
    text=build_start_message(first_name, use_custom_emojis=False),
    reply_markup=build_start_keyboard(use_custom_emojis=False),
)
```
- **Explanation:** When `FORCE_JOIN_CHANNEL_ID` is enabled and a new user opens `https://t.me/<Bot>?start=ref_12345`, `ForceJoinMiddleware` intercepts `/start ref_12345` before `handle_start` executes. After joining and tapping `✅ I Joined` (`fj:verify`), `handle_force_join_verify` edits the message directly into a plain text `/start` card (missing `bot_username`, `"Add to Group"`, banner photo, and admin alert) without saving `referrer_id` or calling `referral_repo.register_start_and_apply_referral()`. If the user then pastes a URL, `start_discovery`/`enqueue_direct_download` creates their `users` row with `referral_count` uncredited, permanently blocking referral attribution even if they later tap the referral link again.
- **Realistic Impact:** Every new referred user on a Force-Join-enabled deployment fails to credit their referrer unless they tap the referral link a second time *before* sending any URL.
- **Safe Validation Steps:** Trace `dp.message.outer_middleware(fj_middleware)` (`bot/dispatcher.py:69`) -> `ForceJoinMiddleware.__call__` -> `handle_force_join_verify`.
- **Recommended Solution:** When `ForceJoinMiddleware` blocks a `/start ref_<id>` message, store the pending `referrer_id` in Redis (`pending_ref:<user_id>`, TTL 24h) or allow `/start` referral attribution to record a pending referral, and execute `_track_welcome_interaction` + `_notify_referrer_credit` + `_dispatch_welcome_response` inside `handle_force_join_verify` upon successful verification.
- **Dependencies / Risks:** Ensure `fj:verify` still respects anti-abuse rules (`referred_user_id != referrer_id`, new user only).
- **Status:** Confirmed.

---

### BUG-004: `ProviderCircuitBreaker`, `/disable_provider`, `/enable_provider`, and `User.is_banned` Are Unwired Dead Controls
- **Severity:** High
- **Category:** Broken Admin Controls / State Management
- **File & Line:** [bot/handlers/admin.py](file:///c:/Users/kshit/fetchium/bot/handlers/admin.py#L639-L682), [bot/main.py](file:///c:/Users/kshit/fetchium/bot/main.py#L220-L221), [core/providers/registry.py](file:///c:/Users/kshit/fetchium/core/providers/registry.py#L34-L91), [database/models.py](file:///c:/Users/kshit/fetchium/database/models.py#L44)
- **Relevant Code Evidence:**
  - `git grep ProviderCircuitBreaker` shows `circuit_breaker` is ONLY instantiated in `bot/main.py` and read in `admin.py` (`/provider_status`), never invoked in `OrchestratorJobService`, `ProviderRegistry`, `discovery_worker`, or `processing_worker`.
  - `admin.py:657, 670` mutates `bot`'s in-memory `CompatibilityRegistry` and executes `UPDATE provider_registry ...` (table is empty; workers never read either).
  - `User.is_banned` is never checked at intake, callback, or worker execution.
- **Explanation:** Toggling a provider with `/disable_provider youtube` returns `"DISABLED"` in Telegram but leaves all discovery/processing workers extracting from that provider unimpeded; `/provider_status` permanently shows `"0 tripped"`; banned users can still run jobs.
- **Realistic Impact:** Operators cannot shed load or block broken providers during upstream outages, and banned users are not blocked from using the bot.
- **Safe Validation Steps:** Confirmed via full repository `git grep` across `bot/`, `core/`, `workers/`, `database/`.
- **Recommended Solution:** Store disabled provider IDs and circuit-breaker state in Redis (`disabled:provider:<id>` / `cb_breaker:<id>` ZSET), enforce checks in `ProviderRegistry` / `processing_worker` / `discovery_worker`, and enforce `is_banned` check in bot intake middleware (cached briefly in Redis).
- **Dependencies / Risks:** Need canonical `provider_id` mapping between `CompatibilityRegistry` entries (`ytdlp_youtube`, etc.) and `YtDlpAdapter` extractors.
- **Status:** Confirmed.

---

### BUG-005: `discovery_worker` and `browser_worker` (`queue:discover`, `queue:browser_discover`) Are Bypassed / Unreachable in Live Flow
- **Severity:** High
- **Category:** Architecture / Broken Multi-Item Discovery Flow
- **File & Line:** [bot/services/orchestrator.py](file:///c:/Users/kshit/fetchium/bot/services/orchestrator.py#L31), [bot/handlers/urls.py](file:///c:/Users/kshit/fetchium/bot/handlers/urls.py#L209-L266), [workers/discovery_worker.py](file:///c:/Users/kshit/fetchium/workers/discovery_worker.py#L1-L341), [workers/browser_worker.py](file:///c:/Users/kshit/fetchium/workers/browser_worker.py#L1-L177)
- **Relevant Code Evidence:**
```python
# bot/services/orchestrator.py:31
class OrchestratorJobService:
    supports_direct_download: bool = True
```
```python
# bot/handlers/urls.py:209-211
direct_enabled = getattr(job_service, "supports_direct_download", False) is True
if direct_enabled and callable(enqueue_direct):
    ... # returns at line 266!
```
- **Explanation:** Because `supports_direct_download = True`, all URLs enter `enqueue_direct_download()` -> `queue:process` directly. Consequently:
  1. `start_discovery()` (multi-video paginated selection, format/quality picker, voice note button) is never executed for any user.
  2. Multi-file TeraBox folders silently download only file #0 (`terabox_provider.py:1429`).
  3. `queue:discover` (`workers/discovery_worker.py`) and `queue:browser_discover` (`workers/browser_worker.py`) are never pushed tasks (`git grep enqueue_discovery` / `enqueue_browser_discovery` confirms zero callers outside worker shutdown requeueing!).
  4. Note also that if `supports_direct_download` were toggled to `False`, `start_discovery()` runs `self._registry.discover_with_fallback()` synchronously **inside `bot.main`** rather than queueing onto `queue:discover`, meaning `discovery_worker` and `browser_worker` are still unused!
- **Realistic Impact:** Dedicated systemd services (`mediasaveo-discovery@{1..2}`, `mediasaveo-browser@1`) and Docker `worker-browser` sit completely idle while multi-video/JS-rendered sites fail instead of escalating to Playwright or showing item/quality selection.
- **Safe Validation Steps:** Confirmed via `git grep enqueue_discovery` and `git grep enqueue_browser_discovery`.
- **Recommended Solution:** Clarify intended UX: keep `direct_mode` as fast-path only for known single-video/auto-DL flows (or add `/formats` / per-platform rule), route multi-item/JS-fallback URLs asynchronously through `queue:discover` -> `queue:browser_discover` (sending the interactive keyboard back via bot listener on completion).
- **Dependencies / Risks:** Asynchronous discovery requires a completion event/callback from `discovery_worker`/`browser_worker` to `bot.main` to render keyboards.
- **Status:** Confirmed.

---

### BUG-006: `/status`, `/cancel`, `cb:cancel`, and Admin `/jobs` Miss Active `direct_mode` Jobs
- **Severity:** High
- **Category:** Incorrect State Management
- **File & Line:** [bot/services/orchestrator.py](file:///c:/Users/kshit/fetchium/bot/services/orchestrator.py#L547-L648), [bot/handlers/status.py](file:///c:/Users/kshit/fetchium/bot/handlers/status.py#L14-L47), [bot/handlers/admin.py](file:///c:/Users/kshit/fetchium/bot/handlers/admin.py#L565-L584)
- **Relevant Code Evidence:**
  - `enqueue_direct_download()` (`orchestrator.py:501-611`) never creates a `Job` row in PostgreSQL (`direct_mode` skips DB writes).
  - `cancel_job()`, `cancel_all_user_jobs()`, `list_user_jobs()`, and `admin.py` `/jobs` all query `JobRepository` (`jobs` table) and find **0 rows**!
- **Explanation:** Even though `cb:cancel` attaches a Cancel button in `urls.py:249`, tapping `[Cancel]` calls `job_service.cancel_job()` -> `self._job_repo.get_owned_job(...)` -> returns `None` -> returns `False` **without ever calling `self._queue.request_cancel(job_id)`**!
- **Realistic Impact:**
  - Clicking `[Cancel]` on ANY direct-mode download edits the message to `"Cancelled"` (`callbacks.py:147`) while **`processing_worker` continues downloading, remuxing, and uploading the file to the user!**
  - `/cancel` replies `"No active jobs to cancel."` even while a 1.5 GB download is running!
  - `/status` and `/jobs` report 0 active jobs.
- **Safe Validation Steps:** Trace `bot/handlers/urls.py:249-265` -> `callbacks.py:144-151` -> `orchestrator.py:613-624`.
- **Recommended Solution:** Store lightweight active direct-mode job metadata in Redis (`active_job:<job_id>` hash with `user_id`, `chat_id`, `status_message_id`, `url_redacted`, `stage`, TTL `2h`) and check Redis in `cancel_job`, `cancel_all_user_jobs`, `list_user_jobs`, and admin `/jobs` (instead of relying solely on Postgres `Job` rows).
- **Dependencies / Risks:** Ensure `cancel_job` verifies `user_id` ownership against Redis `active_job:<job_id>` before calling `request_cancel(job_id)`.
- **Status:** Confirmed.

---

### BUG-007: `YtDlpAdapter.download()` Lacks `noplaylist: True`, Triggering Full Playlist Downloads in `direct_mode`
- **Severity:** High
- **Category:** Runtime Resource Exhaustion / Incorrect Extractor Options
- **File & Line:** [core/providers/ytdlp_adapter.py](file:///c:/Users/kshit/fetchium/core/providers/ytdlp_adapter.py#L1358-L1365), [core/providers/ytdlp_adapter.py](file:///c:/Users/kshit/fetchium/core/providers/ytdlp_adapter.py#L545-L552)
- **Relevant Code Evidence:**
```python
# core/providers/ytdlp_adapter.py:1358-1365
opts.update(
    {
        "format": req_fmt,
        "outtmpl": str(workspace_dir / "%(id)s.%(ext)s"),
        "max_filesize": request.max_file_size_bytes,
        "progress_hooks": [_hook],
    }
)
```
- **Explanation:** `discover()` sets `"playlistend": max_items` and `_try_download_from_extracted_info()` sets `"noplaylist": True`, but `YtDlpAdapter.download()` omits `"noplaylist": True` and `"playlistend"`. When a playlist link (or `watch?v=...&list=...`) arrives in `direct_mode`, `yt-dlp` attempts to download the entire playlist sequentially into `workspace_dir`, after which `_resolve_nonempty_download()` picks only the single largest file.
- **Realistic Impact:** Wastes huge bandwidth, disk/`/dev/shm` space, and worker capacity up to the 900s timeout before failing or delivering just one video.
- **Safe Validation Steps:** Inspect `YtDlpAdapter.download()` lines 1352–1367 (`noplaylist` absent).
- **Recommended Solution:** Set `"noplaylist": True` and `"playlist_items": "1"` in `download()` `opts` (or detect playlists via flat discovery and reject/paginate cleanly).
- **Dependencies / Risks:** None for single-item downloads; playlists should be handled via discovery mode if multi-item selection is re-enabled.
- **Status:** Confirmed.

---

### BUG-008: Race Condition Between `_attach_cancel_btn` Background Task and Worker `ProgressEvent` Edits
- **Severity:** Medium
- **Category:** Async Concurrency Race Condition
- **File & Line:** [bot/handlers/urls.py](file:///c:/Users/kshit/fetchium/bot/handlers/urls.py#L228-L266), [bot/main.py](file:///c:/Users/kshit/fetchium/bot/main.py#L67-L128)
- **Relevant Code Evidence:**
```python
# bot/handlers/urls.py:228-266
job_id = await enqueue_direct(...)
...
_fire_bg_ui(_attach_cancel_btn())  # edits message back to "Downloading media... 0%" asynchronously!
```
- **Explanation:** `enqueue_direct()` pushes `ProcessingTask` to Redis *before* `_attach_cancel_btn()` runs. On fast cache hits or fast failures, `processing_worker` publishes `"Completed"` (which deletes `status_msg`) or `"Failed"` (error card) before or concurrently with `_attach_cancel_btn()` editing `status_msg` back to `0%` `"Downloading media..."`.
- **Realistic Impact:** Users briefly or permanently see `"Downloading [░░░░░░░░░░] 0%"` stuck in chat even after the media was delivered or failed, or `_attach_cancel_btn()` fails silently with deleted message.
- **Safe Validation Steps:** Trace execution order in `urls.py:228-265`.
- **Recommended Solution:** Pre-generate `job_uuid = str(uuid4())` or mint the cancel button *before* `LPUSH` onto `queue:process` (or include the cancel keyboard directly in the initial `message.answer(...)` once validated).
- **Dependencies / Risks:** Must still check rate-limit/SSRF before creating `status_msg` and cancel tokens.
- **Status:** Confirmed.

---

### BUG-009: `YtDlpAdapter.download()` Treats `asyncio.TimeoutError` as Transient Error and Retries Up to 3x (~45 Minutes)
- **Severity:** Medium
- **Category:** Incorrect Retry & Timeout Handling
- **File & Line:** [core/providers/ytdlp_adapter.py](file:///c:/Users/kshit/fetchium/core/providers/ytdlp_adapter.py#L431-L440), [core/providers/ytdlp_adapter.py](file:///c:/Users/kshit/fetchium/core/providers/ytdlp_adapter.py#L1411), [core/providers/ytdlp_adapter.py](file:///c:/Users/kshit/fetchium/core/providers/ytdlp_adapter.py#L1600-L1712)
- **Relevant Code Evidence:**
```python
# core/providers/ytdlp_adapter.py:431-434
def is_transient_range_or_conn_error(exc: Exception) -> bool:
    if isinstance(exc, (TimeoutError, ConnectionResetError)):
        return True
```
- **Explanation:** When `_execute_attempt` hits `asyncio.wait_for(..., timeout=self._download_timeout)` (default 900s), `except (TimeoutError, ...) as exc:` enters the fallback path and checks `if not is_transient_range_or_conn_error(exc):` at line 1600 — which evaluates `False` because `is_transient_range_or_conn_error(TimeoutError())` returns `True`! It then retries via `_build_retry_opts()` (another 900s) and `_build_retry_opts(hls_ffmpeg=True)` (another 900s). Note also that inside `asyncio.to_thread(self._download_sync, ...)`, cancelling `asyncio.wait_for` does **NOT** kill the blocked `yt-dlp` OS thread or child `ffmpeg`/`aria2c` process (`asyncio.to_thread` cannot interrupt blocking C/socket calls!).
- **Realistic Impact:** Hung downloads stall a worker semaphore slot for up to `3 * 900s = 45 minutes`, while orphaned OS threads keep running in the threadpool after timeout!
- **Safe Validation Steps:** Call `is_transient_range_or_conn_error(TimeoutError())` -> returns `True`; trace line 1600 (`not True` -> proceeds to line 1612).
- **Recommended Solution:** Map `asyncio.TimeoutError` exceeding the overall `download_timeout_seconds` budget immediately to `ErrorCode.JOB_TIMEOUT` (only treat per-attempt short socket timeouts as transient if remaining budget allows), and run `yt-dlp` in an isolated subprocess (or check cancellation hook inside `yt-dlp` `progress_hooks` raising `DownloadCancelled`) so timeouts actually terminate the download work!
- **Dependencies / Risks:** `yt-dlp` `progress_hooks` raising an exception cleanly aborts `YoutubeDL` immediately during download; subprocess mode would prevent threadpool leaks altogether.
- **Status:** Confirmed.

---

### BUG-010: Shared Mutable State Race on `YtDlpAdapter` Singleton (`_last_download_metadata` & `_last_cookies_status`)
- **Severity:** High
- **Category:** Concurrency / Race Condition
- **File & Line:** [core/providers/ytdlp_adapter.py](file:///c:/Users/kshit/fetchium/core/providers/ytdlp_adapter.py#L689), [core/providers/ytdlp_adapter.py](file:///c:/Users/kshit/fetchium/core/providers/ytdlp_adapter.py#L738), [core/providers/ytdlp_adapter.py](file:///c:/Users/kshit/fetchium/core/providers/ytdlp_adapter.py#L826), [core/providers/ytdlp_adapter.py](file:///c:/Users/kshit/fetchium/core/providers/ytdlp_adapter.py#L1390-L1398), [workers/processing_worker.py](file:///c:/Users/kshit/fetchium/workers/processing_worker.py#L1032)
- **Relevant Code Evidence:**
```python
# core/providers/ytdlp_adapter.py:1390-1398
async def _execute_attempt(attempt_opts: dict[str, Any]) -> Path:
    self._last_download_metadata = {}
    candidate = await asyncio.wait_for(
        asyncio.to_thread(self._download_sync, download_url, attempt_opts),
        timeout=self._download_timeout,
    )
    resolved = _resolve_nonempty_download(candidate, workspace_dir)
    if metadata_out is not None and self._last_download_metadata:
        metadata_out.update(self._last_download_metadata)
```
- **Explanation:** `processing_worker` constructs one `YtDlpAdapter` instance shared across `max_concurrent_jobs = 3` concurrent tasks. Two concurrent downloads overwrite `self._last_download_metadata` and `self._last_cookies_status` on `self`.
- **Realistic Impact:** Task A can lose its title (`self._last_download_metadata = {}` by Task B) or inherit Task B's video title in its Telegram caption, or log inaccurate cookie status.
- **Safe Validation Steps:** Inspect `_execute_attempt` and `_download_sync` (`self._last_download_metadata`) under concurrent execution (`processing_worker.py:1059`).
- **Recommended Solution:** Pass a local `meta_dict` into `_download_sync()` and return `(Path, dict)` from `_download_sync()` directly instead of mutating `self`. Return `(opts, cookies_status)` as a local value from `_base_ydl_opts()`.
- **Dependencies / Risks:** Minor internal signature refactor; zero public API breakage.
- **Status:** Confirmed.

---

### BUG-011: Shared Mutable `_last_message_ids` & Unlocked `BotTokenMTProtoUploader.start()` Across Concurrent Worker Jobs
- **Severity:** High
- **Category:** Concurrency / Race Condition / Crash Risk
- **File & Line:** [bot/services/delivery_transport.py](file:///c:/Users/kshit/fetchium/bot/services/delivery_transport.py#L32-L43), [core/delivery/mtproto_client.py](file:///c:/Users/kshit/fetchium/core/delivery/mtproto_client.py#L82-L142), [core/delivery/mtproto_client.py](file:///c:/Users/kshit/fetchium/core/delivery/mtproto_client.py#L195-L275), [core/delivery/router.py](file:///c:/Users/kshit/fetchium/core/delivery/router.py#L132-L224)
- **Relevant Code Evidence:**
```python
# delivery_transport.py:74, 134 (shared across max_concurrent_jobs=3 in processing_worker!)
self._last_message_ids.clear()
... # await send_video / send_media_group
self._record_message_id(msg)
# router.py:184
pop_ids = getattr(self._transport, "pop_last_message_ids", None)
```
```python
# mtproto_client.py:90-141, 158-159
if self._client is None:
    await self.start()  # No asyncio.Lock! Opens SQLite session mediasaveo_mtproto.session
```
- **Explanation:**
  1. `processing_worker` shares one `AiogramDeliveryTransport` and one `BotTokenMTProtoUploader` across up to 3 concurrent tasks. While Task A awaits Telegram upload, Task B calls `self._last_message_ids.clear()` and writes its own `msg.message_id`. Task A pops Task B's message ID and schedules safety auto-deletion on **Task B's chat/message**!
  2. Two concurrent `>50 MB` uploads on cold start both call `self.start()` concurrently without an `asyncio.Lock`, risking `Telethon` SQLite session lock crashes (`sqlite3.OperationalError: database is locked`), especially across 4 systemd `processing` instances sharing the same `WorkingDirectory` and `MTPROTO_SESSION_NAME=mediasaveo_mtproto`!
- **Realistic Impact:** Cross-chat wrong message auto-deletion under concurrent non-core/TeraBox uploads, and `MTProto` startup/session-file SQLite lock failures across concurrent jobs and worker instances.
- **Safe Validation Steps:** Inspect `processing_worker.py:986-1012` + `deploy/systemd/mediasaveo-processing@.service` (all 4 instances run in `/home/codera1ex/MediaSaveo` with the same `MTPROTO_SESSION_NAME`).
- **Recommended Solution:**
  1. Return `delivered_message_ids` directly from `send_by_file_id()`, `send_output_bot_api()`, and `upload_media()` (or inside a `TransportSendResult` DTO) instead of storing `_last_message_ids` on shared singletons.
  2. Guard `BotTokenMTProtoUploader.start()` with an `asyncio.Lock`, and use per-worker or `MemorySession()` (`Telethon` `StringSession()`/`MemorySession` since Bot-Token auth logs in cleanly without needing persistent SQLite state, eliminating multi-process `.session` lock contention!).
- **Dependencies / Risks:** `MemorySession` performs `ImportBotAuthorizationRequest` once per worker startup rather than reusing `.session` file (safe and fast for bot tokens).
- **Status:** Confirmed.

---

### BUG-012: `TeraboxProvider.download()` Resolves All Folder `dlink`s Unnecessarily & `auto_delete` Pops Before Deletion
- **Severity:** Medium
- **Category:** Logic Bug / Data Loss on Transient Failure
- **File & Line:** [core/providers/terabox_provider.py](file:///c:/Users/kshit/fetchium/core/providers/terabox_provider.py#L1422-L1436), [core/delivery/auto_delete.py](file:///c:/Users/kshit/fetchium/core/delivery/auto_delete.py#L41-L60)
- **Relevant Code Evidence:**
  - `terabox_provider.py:1423`: `disc = await self.discover(request.source_url, max_items=25)` resolves `dlink` for up to 25 files even when only downloading item #0 in `direct_mode`. Also line 522 (`with contextlib.suppress(httpx.HTTPError, SSRFError):`) suppresses `SSRFError` on share page fetch.
  - `auto_delete.py:50-59`: `zrangebyscore` followed by `zrem` deletes the due auto-delete entries from Redis *before* `bot.delete_message()` runs in `cleanup_worker.py:70-90`.
- **Realistic Impact:**
  - Multi-file TeraBox shares fail or hit rate limits (`errno=400141`) prematurely because `direct_mode` needlessly calls `/share/download` on 25 files instead of 1.
  - Transient Telegram network hiccups or >10s `RetryAfter` during `cleanup_worker` auto-delete permanently discard the Redis entry, leaving temporary safety/TeraBox files undeleted in chat forever.
- **Safe Validation Steps:** Trace `terabox_provider.py:1422-1444` and `cleanup_worker.py:70-90` + `auto_delete.py:41-60`.
- **Recommended Solution:** Add a `resolve_dlinks_limit` or `target_item_index=0` fast path in `TeraboxProvider.discover()`, do not suppress `SSRFError` in `_fetch_share_info`, and remove each `AutoDeleteEntry` from `autodelete:messages` (`ZREM`) *only after* `bot.delete_message()` succeeds or fails with permanent `TelegramBadRequest`/`TelegramForbiddenError`.
- **Dependencies / Risks:** Keep retry backoff / max-age (e.g., 24h) on failed `delete_message` so deleted/ancient messages don't loop forever.
- **Status:** Confirmed.

---

### BUG-013: `_progress_listener` Sequential Blocking & `updaters` Memory Leak; Inline `execute_throttled_broadcast`; `ref:claim` `tg://user?id=` Failure
- **Severity:** Medium
- **Category:** Event Loop Blocking / Memory Leak / Silent Callback Error
- **File & Line:** [bot/main.py](file:///c:/Users/kshit/fetchium/bot/main.py#L52-L128), [bot/handlers/admin.py](file:///c:/Users/kshit/fetchium/bot/handlers/admin.py#L902), [bot/handlers/referrals.py](file:///c:/Users/kshit/fetchium/bot/handlers/referrals.py#L64), [bot/handlers/referrals.py](file:///c:/Users/kshit/fetchium/bot/handlers/referrals.py#L82-L84), [bot/handlers/referrals.py](file:///c:/Users/kshit/fetchium/bot/handlers/referrals.py#L207-L212)
- **Explanation:**
  1. `_progress_listener` awaits `updater.update(...)` (`bot.edit_message_text`) inline inside the Redis Pub/Sub loop, delaying progress updates for other concurrent jobs and leaking `updaters[job_id]` if a worker crashes without sending `completed=True`.
  2. `adm:bc_ok` awaits `execute_throttled_broadcast()` inline inside the callback handler, exceeding webhook HTTP timeouts for >1,000 users.
  3. `ref:claim` falls back to `tg://user?id=...` if admin username cannot be resolved; if Telegram returns `BUTTON_USER_INVALID` (`TelegramBadRequest`), `_safe_render_edit` silently drops the edit (`idx == 1` returns) while line 212 still answers `"Eligible to claim!"`.
- **Realistic Impact:** Delayed progress cards during heavy traffic, slow memory growth in `bot.main`, webhook retries during large broadcasts, and unupdated claim UI when admin privacy prevents `tg://user?id=` buttons.
- **Safe Validation Steps:** Inspect lines referenced above.
- **Recommended Solution:** Dispatch `_progress_listener` edits via per-`job_id` bounded task/eviction TTL (e.g., evict `updaters` entries older than 1h), run broadcasts in a background `asyncio.Task` reporting completion asynchronously, and fall back to text instructions (without invalid `tg://user?id=` button) if `edit_*` fails.
- **Status:** Confirmed.

---

### BUG-014: Missing `reply_markup` and `file_id` Caching on MTProto (`> 50 MB`) Deliveries & `mypy` Failure on `tests/`
- **Severity:** Medium
- **Category:** Feature Parity Bug / CI Quality Gate Failure
- **File & Line:** [core/delivery/router.py](file:///c:/Users/kshit/fetchium/core/delivery/router.py#L217-L222), [core/delivery/mtproto_client.py](file:///c:/Users/kshit/fetchium/core/delivery/mtproto_client.py#L276-L280), [bot/handlers/callbacks.py](file:///c:/Users/kshit/fetchium/bot/handlers/callbacks.py#L164-L184), [Makefile](file:///c:/Users/kshit/fetchium/Makefile#L8), [docs/RUNBOOK.md](file:///c:/Users/kshit/fetchium/docs/RUNBOOK.md#L35)
- **Relevant Code Evidence:**
  - `router.py:217`: `reply_markup` passed to `deliver_file` is ignored on the MTProto branch (`upload_media` has no `reply_markup` parameter), and `mtproto_client.py:280` returns `(None, doc_id)` so large files are never cached.
  - `callbacks.py:164-184` (`alt` button): spawns `enqueue_direct_download` without attaching a `[Cancel]` button to `status_msg`.
  - `.venv\Scripts\python.exe -m mypy bot core workers database tests` fails with **48 errors across 9 test files** (even though `Makefile` and `RUNBOOK.md` document that exact command as the `typecheck` quality gate!).
- **Realistic Impact:** `>50 MB` videos lack `"Audio (MP3)"` / `"Best HD"` buttons and never populate `media_cache` (despite `ADR-001` claiming MTProto yields Bot-API `file_id`s); `make check` / `make typecheck` fails in CI.
- **Recommended Solution:** Forward Bot-API-compatible `reply_markup` (or bridge via `MTPROTO_DUMP_CHAT_ID` + `Bot.forward_message`/`copy_message` to capture Bot API `file_id` and attach `aiogram` `reply_markup`), attach Cancel button in `callbacks.py` `alt` flow, and fix test type annotations in `tests/`.
- **Status:** Confirmed.
