# Media Saveo — Prioritized Remediation Plan & Open Questions

**Audit Date:** 2026-12-02  
**Branch:** `feat/terabox-adapter` (HEAD `cf91c4b`)  
**Note:** No code changes have been made. Proceed with remediation only after explicit user approval.

---

## Phase Priority Matrix

### P0 — Critical Security & Data/Core-Flow Fixes (Fix Immediately)
1. **Fix 15-Minute Global Cache Wipe (**BUG-001** / **PERF-001**)**
   - **Files:** [workers/cleanup_worker.py](file:///c:/Users/kshit/fetchium/workers/cleanup_worker.py#L93-L105), [database/repositories/cache_repo.py](file:///c:/Users/kshit/fetchium/database/repositories/cache_repo.py#L97-L102), [tests/unit/test_zero_retention_purge.py](file:///c:/Users/kshit/fetchium/tests/unit/test_zero_retention_purge.py)
   - **Action:** Stop calling `cache_repo.purge_all()` and `queue.purge_stale_cache_keys()` every 15 minutes (or replace with TTL-based pruning of stale rows older than e.g. 30 days) so `TwoTierMediaCache` actually delivers `<1s` cache hits.
2. **Harden Outbound SSRF & DNS Rebinding Across Downloaders (**SEC-001**, **SEC-002**)**
   - **Files:** [core/security/ssrf.py](file:///c:/Users/kshit/fetchium/core/security/ssrf.py), [core/providers/direct_media_adapter.py](file:///c:/Users/kshit/fetchium/core/providers/direct_media_adapter.py), [core/providers/webpage_fallback.py](file:///c:/Users/kshit/fetchium/core/providers/webpage_fallback.py), [core/providers/terabox_provider.py](file:///c:/Users/kshit/fetchium/core/providers/terabox_provider.py), [core/providers/ytdlp_adapter.py](file:///c:/Users/kshit/fetchium/core/providers/ytdlp_adapter.py), [core/providers/gallery_adapter.py](file:///c:/Users/kshit/fetchium/core/providers/gallery_adapter.py), `deploy/systemd/*.service`
   - **Action:**
     - Bind `httpx` connections to `target.pinned_ip` via custom `httpcore` network backend (preserving TLS SNI & `Host`).
     - Enforce OS/cgroup egress denial (`IPAddressDeny=10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 127.0.0.0/8 169.254.0.0/16 100.64.0.0/10 ::1/128 fc00::/7 fe80::/10`) on all worker systemd services and/or route `yt-dlp` / `gallery-dl` / Chromium through an SSRF-enforcing local proxy.
     - Stop suppressing `SSRFError` in `TeraboxProvider._fetch_share_info`.
3. **Restrict TeraBox Cookie Domain Scope (**SEC-003**)**
   - **Files:** [core/providers/terabox_provider.py](file:///c:/Users/kshit/fetchium/core/providers/terabox_provider.py#L117-L121)
   - **Action:** Replace substring matching (`"terabox" in host`) with an exact domain/suffix allowlist before attaching `OPERATOR_TERABOX_COOKIE`.
4. **Require `WEBHOOK_SECRET` in Webhook Mode & Default Bind to `127.0.0.1` (**SEC-004**)**
   - **Files:** [core/config.py](file:///c:/Users/kshit/fetchium/core/config.py#L40-L44), [bot/main.py](file:///c:/Users/kshit/fetchium/bot/main.py#L154-L188)
   - **Action:** Validate non-empty `webhook_secret` (`>=16` chars) whenever `bot_mode == "webhook"`, and default `webhook_host` to `"127.0.0.1"`.

---

### P1 — High-Impact Functional Bugs, Concurrency Races & Safety Controls
5. **Fix `ForceJoinMiddleware` Dropping Referral Attribution (**BUG-003**)**
   - **Files:** [bot/middlewares/force_join.py](file:///c:/Users/kshit/fetchium/bot/middlewares/force_join.py), [bot/handlers/start_help.py](file:///c:/Users/kshit/fetchium/bot/handlers/start_help.py#L574-L609)
   - **Action:** Persist pending `ref_<referrer_id>` per `user_id` when Force-Join blocks `/start`, and complete registration/referral credit/two-way notification inside `fj:verify` (rendering the full start banner + buttons).
6. **Eliminate Shared Singleton Races in Workers (**BUG-010**, **BUG-011**, **REL-006**)**
   - **Files:** [core/providers/ytdlp_adapter.py](file:///c:/Users/kshit/fetchium/core/providers/ytdlp_adapter.py), [bot/services/delivery_transport.py](file:///c:/Users/kshit/fetchium/bot/services/delivery_transport.py), [core/delivery/mtproto_client.py](file:///c:/Users/kshit/fetchium/core/delivery/mtproto_client.py), [core/delivery/router.py](file:///c:/Users/kshit/fetchium/core/delivery/router.py)
   - **Action:** Return `delivered_message_ids` and `download_metadata` directly from methods (no mutable `_last_message_ids` / `_last_download_metadata` / `_last_cookies_status` on shared adapters), add `asyncio.Lock` around MTProto `start()`, and switch Bot-Token MTProto to `MemorySession` to prevent multi-process SQLite session locks.
7. **Fix `direct_mode` Cancellation, `/status`, `/jobs`, and Missing `noplaylist` (**BUG-006**, **BUG-007**, **BUG-008**, **SEC-007**)**
   - **Files:** [bot/services/orchestrator.py](file:///c:/Users/kshit/fetchium/bot/services/orchestrator.py), [bot/handlers/urls.py](file:///c:/Users/kshit/fetchium/bot/handlers/urls.py), [core/queue/job_queue.py](file:///c:/Users/kshit/fetchium/core/queue/job_queue.py), [core/providers/ytdlp_adapter.py](file:///c:/Users/kshit/fetchium/core/providers/ytdlp_adapter.py#L1358)
   - **Action:**
     - Store active direct-mode jobs in Redis so `[Cancel]`, `/cancel`, `/status`, and `/jobs` actually cancel and report running jobs.
     - Mint `[Cancel]` button *before* `LPUSH queue:process` to eliminate `_attach_cancel_btn` races.
     - Add `"noplaylist": True` in `YtDlpAdapter.download()`.
     - Make `try_acquire_user_slot` an atomic Redis Lua script and release user slots only when the worker finishes/aborts.
8. **Wire `media_cache` + `bot_username` into `bot/main.py` for Inline Mode (**BUG-002**)**
   - **Files:** [bot/main.py](file:///c:/Users/kshit/fetchium/bot/main.py#L219), [bot/handlers/inline.py](file:///c:/Users/kshit/fetchium/bot/handlers/inline.py)
9. **Enforce Rate Limits Before Sending Status Messages, Enforce `User.is_banned`, and Wire Provider Disable/Circuit Breaker (**SEC-006**, **BUG-004**)**
   - **Files:** [bot/handlers/urls.py](file:///c:/Users/kshit/fetchium/bot/handlers/urls.py), [bot/handlers/start_help.py](file:///c:/Users/kshit/fetchium/bot/handlers/start_help.py), [core/queue/job_queue.py](file:///c:/Users/kshit/fetchium/core/queue/job_queue.py), [core/providers/registry.py](file:///c:/Users/kshit/fetchium/core/providers/registry.py)
   - **Action:** Use atomic Lua rate-limit scripts prior to sending Telegram status messages, rate-limit `/start` admin alerts, enforce `is_banned`, and store provider disable/circuit-breaker states in Redis checked by workers.

---

### P2 — Reliability, Timeout/Retry Safety & Performance Optimizations
10. **Stop Retrying Hard Timeouts (`TimeoutError`) & Propagate Cancellation Into `yt-dlp`/`FFmpeg` (**BUG-009**, **REL-002**)**
    - Fix `is_transient_range_or_conn_error` for `TimeoutError`, enforce total wall-clock budget, and check a cancellation event in `yt-dlp` hooks / run in cancellable subprocesses.
11. **Disable Unsafe Default `/dev/shm` tmpfs for 2 GB Files & Tune DB/Redis Pools (**REL-003**, **REL-004**, **REL-001**)**
    - Set `ENABLE_TMPFS_WORKSPACE=false` by default (or gate strictly on free RAM & small files), cap per-process DB/Redis pools, and migrate `queue:process` to reliable Redis `BLMOVE` / Streams with crash recovery.
12. **Fix `auto_delete.py` Pop-Before-Delete Data Loss & Remove Duplicate In-Worker Sleep (**BUG-012**, **REL-006**)**
13. **Optimize Critical-Path Latency (**PERF-002**, **PERF-003**, **PERF-004**, **PERF-006**)**
    - Cache `welcome_banner.jpg` `file_id`, run `/start` admin/referrer alerts off the welcome-card critical path, consolidate `get_stats_24h()` into 2–3 SQL queries, move `read_disk_storage()` + `build_groups_excel_workbook()` to `asyncio.to_thread()`, resolve only target item `dlink` in `TeraboxProvider.download()`, and run `execute_throttled_broadcast` as a background task.
14. **Harden DNS Fallback (`secrets.randbits(16)`) & Reject Embedded URL Credentials (**SEC-005**, **SEC-008**)**

---

### P3 — Supply Chain, Deployment Hygiene & Test Gates
15. **Decide & Wire Discovery/Browser Workers + MTProto `reply_markup`/`file_id` Caching (**BUG-005**, **BUG-014**)**
16. **Add Lockfile (`uv.lock`), `pip-audit` CI Gate, Align `Dockerfile.bot` (`deno`/`ejs`) & `docker-compose.yml`, Fix 48 Test `mypy` Errors (**SEC-009**, **REL-005**, **BUG-014**)**

---

## Questions Requiring Clarification Before Remediation

1. **Zero-Retention vs `file_id` Cache Policy (`BUG-001`):** `tests/unit/test_zero_retention_purge.py` and `cleanup_worker.py` purge ALL `media_cache` and Redis `cache:*` keys every 15 minutes, while `processing_worker.py` (`enable_cache_persistence=True`) and `README.md` target a persistent `< 1s` `file_id` cache (except YouTube/Instagram/Pinterest). Which policy is authoritative for production: (a) keep `media_cache` + `cache:fileid:*` across cleanup sweeps with a 7–30 day TTL, or (b) keep zero-retention 15m wiping everywhere?
2. **`direct_mode` vs Discovery/Format-Picker Mode (`BUG-005`):** `OrchestratorJobService.supports_direct_download` is hardcoded to `True`, which skips format selection, multi-video playlists, multi-file TeraBox folders, and `discovery_worker`/`browser_worker`. Should `direct_mode` remain the default for all URLs, or only for single-video quick links (while multi-file TeraBox folders, playlists, or JS-heavy sites route through discovery/browser workers)?
3. **MTProto (`> 50 MB`) Caching & Post-Delivery Buttons (`BUG-014`):** `DECISIONS.md` (`ADR-001`) describes bridging MTProto uploads via `MTPROTO_DUMP_CHAT_ID` to obtain Bot-API `file_id`s, which is not currently implemented (`upload_media` uploads straight to user chat and returns `None` for `file_id`). Should `MTPROTO_DUMP_CHAT_ID` bridging be implemented, or is direct Telethon upload without `file_id` caching / post-delivery buttons intentional?
4. **Clip-Trimming (`01:15-02:30`) & Subtitle Extraction:** Both exist in `FFmpegProcessor` / `MediaContracts` / master plan but have no bot intake/UI triggers. Are they deferred features, or should they be removed/implemented?
5. **Group Non-HTTP `://` Handling:** When someone sends a non-HTTP `foo://bar` string in a group chat, should the bot stay silent rather than posting an error card in the group?
