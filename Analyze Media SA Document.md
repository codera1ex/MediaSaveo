# Analyze Media SA Document

> **Workspace:** c:\Users\kshit\fetchium

---

**User**

`c:\Users\kshit\AppData\Roaming\Trae\User\workspaceStorage\22dd6a67df7805543a0e4fbf1a760a9a\long-text\home\mx6zfu17-t5bw\# MEDIA SA....txt`

**Assistant**

I'll start by reviewing memory for prior context and inspecting the repository state.

The memory path doesn't exist. Let me check the memory dir structure.

Let me check the memory folder and the git state. But first, this is a large task. The user wants a comprehensive audit with 11 deliverables in `audit/final-full-audit/`.

Wait — important: the instruction says "Do NOT modify, delete, rename, format, or rewrite any source file." and "Create a dedicated audit folder, preferably: audit/final-full-audit/". So creating new report files is allowed (it's a deliverable). The audit rules say don't modify source files — creating audit reports is fine.

But there's a conflict with the "NEVER create files unless absolutely necessary" system reminder. Here the user explicitly requests the deliverables, so creating them is necessary and requested.

Let me start by inspecting the git state and repository. Let me also check the memory folder.

This is a huge task. I should use subagents to explore different parts in parallel. But first, let me establish the baseline: git state, existing audit reports.

Let me check memory dir first.

No memory folder exists. Baseline confirmed: branch `feat/terabox-adapter`, HEAD `8f4bd27`. Both Phase 1 (`e433ed7`) and Phase 2 (`25c8f99`) commits exist and are ancestors of HEAD. Let me inspect existing audit state and core config.

No memory exists. This is a large audit; I'll parallelize evidence-gathering across domains while reading the highest-risk files myself.

I'll start by exploring the repository structure to understand the codebase layout, then systematically investigate each area.

I'll perform a comprehensive audit of the Media Saveo Telegram bot codebase. Let me start by exploring the repository structure and then systematically examine each focus area.

Now let me read the key files systematically. I'll start with the main entry points and core architecture files.


Let me read the key files for each focus area systematically. I'll start with the most critical files.


Now let me read the handlers, middlewares, and provider-related files:



I'll read all the audit reports systematically. Let me start by listing the audit directory and reading all the reports in parallel.

I'll conduct a thorough performance audit of the Media Saveo codebase. Let me start by exploring the repository structure and then dive into each area systematically.

Now let me read more critical files in parallel:


Now let me read the provider-related files and queue/worker architecture:



Let me now read the key files in parallel to investigate each area:


Now I have all 8 reports read. Let me also check for any additional issue IDs that may have been referenced but not fully detailed (like BUG-015, BUG-016, SMART-01, SMART-08, etc.) to ensure completeness.


Now let me read the provider adapters, queue, and worker files:




I now have a comprehensive picture. Let me also check for SMART-01 and SMART-08 references and BUG-015/BUG-016 to see if they are formal issue IDs or just casual references.


Now let me read more critical files for the remaining focus areas:



Now I have all the information needed. Let me compile the comprehensive structured summary.

---

# Structured Summary of All Prior Audit Reports

## 1. Report Metadata: Scope, Date, Branch/Commit

| Report | Date | Branch / Commit | Stated Scope |
|---|---|---|---|
| **ARCHITECTURE-AND-FLOW.md** | 2026-12-02 | `feat/terabox-adapter` (HEAD `cf91c4b`) | Technology stack, entry points/runtime services, end-to-end request & download flow, discovery mode flow, Redis keyspace & PostgreSQL schema |
| **BUGS-AND-DEBUGGING-REPORT.md** | 2026-12-02 | `feat/terabox-adapter` (HEAD `cf91c4b`) | Runtime exceptions, async/concurrency hazards, state bugs, queue deadlocks, leaks, and broken feature flows — including bugs hidden beneath passing mocked unit/integration tests |
| **FEATURE-INVENTORY.md** | 2026-12-02 | `feat/terabox-adapter` (HEAD `cf91c4b`) | Code-verified feature inventory: user commands, referral program, platform/media integrations, media processing/delivery/cache, admin control center. Discrepancies between documentation and live runtime code are explicitly flagged |
| **PERFORMANCE-AUDIT-REPORT.md** | 2026-12-02 | `feat/terabox-adapter` (HEAD `cf91c4b`) | Structural bottlenecks, redundant I/O, blocking calls, and concurrency limits in the current pipeline. No unmeasured speedup percentages or latency guarantees promised |
| **PRIORITIZED-REMEDIATION-PLAN.md** | 2026-12-02 | `feat/terabox-adapter` (HEAD `cf91c4b`) | Phase-prioritized remediation plan (P0–P3) and open questions requiring clarification. Note: "No code changes have been made. Proceed with remediation only after explicit user approval." |
| **RELIABILITY-AND-DEVOPS-REPORT.md** | 2026-12-02 | `feat/terabox-adapter` (HEAD `cf91c4b`) | Crash recovery, restart behavior, graceful shutdown, DB/Redis pooling & reconnects, queue durability, `/dev/shm` & disk safety, observability, Docker Compose vs `systemd` parity, and production readiness verdict |
| **SECURITY-AUDIT-REPORT.md** | 2026-12-02 | `feat/terabox-adapter` (HEAD `cf91c4b`) | Defensive code-level security review covering Sections A–G (Secrets, Telegram Bot Security, URL/Downloader SSRF, File/Media Handling, Application Security, Abuse Prevention, Supply Chain) |
| **TEST-RESULTS.md** | 2026-12-02 | `feat/terabox-adapter` (HEAD `cf91c4b`) | Safe local test & static scan results: pytest, ruff, mypy, bandit-style rules, secret tracking, migration chain, config validation, manifest integrity, host/venv runtime tools probe. All checks are local/isolated/non-destructive |

All 8 reports reference the same branch (`feat/terabox-adapter`) and commit (`cf91c4b`) and the same date (2026-12-02).

---

## 2. Consolidated Issue List

### BUG (Bugs and Debugging Report)

| ID | One-line Description | Severity | Status | Primary File(s) |
|---|---|---|---|---|
| **BUG-001** | `cleanup_worker.py` unconditionally wipes ALL `media_cache` DB rows and Redis `cache:*` keys every 15 minutes | Critical | Confirmed (open) | `workers/cleanup_worker.py` (lines 93-105, 146-158), `database/repositories/cache_repo.py` (lines 97-102), `core/queue/job_queue.py` (lines 449-464) |
| **BUG-002** | Inline mode broken: `media_cache=None` and `bot_username=None` in `bot/main.py` | High | Confirmed (open) | `bot/main.py` (line 219, lines 288-302), `bot/handlers/inline.py` (lines 90-131) |
| **BUG-003** | `ForceJoinMiddleware` drops referral attribution (`ref_<id>`) and downgrades welcome card on `fj:verify` | High | Confirmed (open) | `bot/middlewares/force_join.py` (lines 66-96), `bot/handlers/start_help.py` (lines 574-609) |
| **BUG-004** | `ProviderCircuitBreaker`, `/disable_provider`, `/enable_provider`, and `User.is_banned` are unwired dead controls | High | Confirmed (open) | `bot/handlers/admin.py` (lines 639-682), `bot/main.py` (lines 220-221), `core/providers/registry.py` (lines 34-91), `database/models.py` (line 44) |
| **BUG-005** | `discovery_worker` and `browser_worker` (`queue:discover`, `queue:browser_discover`) are bypassed/unreachable in live flow | High | Confirmed (open) | `bot/services/orchestrator.py` (line 31), `bot/handlers/urls.py` (lines 209-266), `workers/discovery_worker.py` (lines 1-341), `workers/browser_worker.py` (lines 1-177) |
| **BUG-006** | `/status`, `/cancel`, `cb:cancel`, and admin `/jobs` miss active `direct_mode` jobs | High | Confirmed (open) | `bot/services/orchestrator.py` (lines 547-648), `bot/handlers/status.py` (lines 14-47), `bot/handlers/admin.py` (lines 565-584) |
| **BUG-007** | `YtDlpAdapter.download()` lacks `noplaylist: True`, triggering full playlist downloads in `direct_mode` | High | Confirmed (open) | `core/providers/ytdlp_adapter.py` (lines 1358-1365, lines 545-552) |
| **BUG-008** | Race condition between `_attach_cancel_btn` background task and worker `ProgressEvent` edits | Medium | Confirmed (open) | `bot/handlers/urls.py` (lines 228-266), `bot/main.py` (lines 67-128) |
| **BUG-009** | `YtDlpAdapter.download()` treats `asyncio.TimeoutError` as transient error and retries up to 3x (~45 minutes) | Medium | Confirmed (open) | `core/providers/ytdlp_adapter.py` (lines 431-440, line 1411, lines 1600-1712) |
| **BUG-010** | Shared mutable state race on `YtDlpAdapter` singleton (`_last_download_metadata` & `_last_cookies_status`) | High | Confirmed (open) | `core/providers/ytdlp_adapter.py` (lines 689, 738, 826, 1390-1398), `workers/processing_worker.py` (line 1032) |
| **BUG-011** | Shared mutable `_last_message_ids` & unlocked `BotTokenMTProtoUploader.start()` across concurrent worker jobs | High | Confirmed (open) | `bot/services/delivery_transport.py` (lines 32-43), `core/delivery/mtproto_client.py` (lines 82-142, 195-275), `core/delivery/router.py` (lines 132-224) |
| **BUG-012** | `TeraboxProvider.download()` resolves all folder `dlink`s unnecessarily & `auto_delete` pops before deletion | Medium | Confirmed (open) | `core/providers/terabox_provider.py` (lines 1422-1436), `core/delivery/auto_delete.py` (lines 41-60) |
| **BUG-013** | `_progress_listener` sequential blocking & `updaters` memory leak; inline `execute_throttled_broadcast`; `ref:claim` `tg://user?id=` failure | Medium | Confirmed (open) | `bot/main.py` (lines 52-128), `bot/handlers/admin.py` (line 902), `bot/handlers/referrals.py` (lines 64, 82-84, 207-212) |
| **BUG-014** | Missing `reply_markup` and `file_id` caching on MTProto (`>50 MB`) deliveries & `mypy` failure on `tests/` | Medium | Confirmed (open) | `core/delivery/router.py` (lines 217-222), `core/delivery/mtproto_client.py` (lines 276-280), `bot/handlers/callbacks.py` (lines 164-184), `Makefile` (line 8), `docs/RUNBOOK.md` (line 35) |

### SEC (Security Audit Report)

| ID | One-line Description | Severity | Status | Primary File(s) |
|---|---|---|---|---|
| **SEC-001** | Subprocess extractors (`yt-dlp` and `gallery-dl`) bypass SSRF redirect and manifest/segment URL validation | Critical | Confirmed (open) | `core/providers/ytdlp_adapter.py` (lines 807-836, 901-904, 1391-1394), `core/providers/gallery_adapter.py` (lines 169-179, 285-290) |
| **SEC-002** | DNS rebinding TOCTOU: validated `pinned_ip` is never bound to actual HTTP/browser connections | High | Confirmed (open) | `core/security/ssrf.py` (lines 62-72, 221-242), `core/providers/direct_media_adapter.py` (lines 204-208), `core/providers/webpage_fallback.py` (lines 476-483), `core/providers/terabox_provider.py` (lines 468-482), `core/providers/browser_ssrf.py` (lines 48-57) |
| **SEC-003** | `TeraboxProvider` sends operator cookies (`ndus`) based on arbitrary substring match in hostname | High | Confirmed (open) | `core/providers/terabox_provider.py` (line 64, lines 117-121, lines 352-378) |
| **SEC-004** | Unauthenticated webhook mode allowed when `WEBHOOK_SECRET` is blank (`0.0.0.0:8080`) | High (when `BOT_MODE=webhook`) | Confirmed (open) | `core/config.py` (lines 40-44), `bot/main.py` (lines 154-160, 165-188) |
| **SEC-005** | Plaintext UDP DNS fallback with fixed transaction ID (`0x1234`) & global `socket.getaddrinfo` monkey-patch | Medium | Confirmed (open) | `core/network/dns_fallback.py` (lines 12-99), `database/session.py` (line 102) |
| **SEC-006** | `User.is_banned` is never enforced & missing per-user/global rate limits on `/start`, commands, and inline queries | Medium | Confirmed (open) | `database/models.py` (line 44), `bot/handlers/urls.py` (lines 212-235), `bot/handlers/start_help.py` (lines 390-445), `bot/handlers/inline.py` (lines 36-149), `core/queue/job_queue.py` (lines 264-278) |
| **SEC-007** | Non-atomic `try_acquire_user_slot` & premature slot release enable concurrency cap bypass | Medium | Confirmed (open) | `core/queue/job_queue.py` (lines 119-133), `bot/services/orchestrator.py` (lines 149-212), `workers/processing_worker.py` (lines 559-630) |
| **SEC-008** | `validate_url()` permits embedded URL credentials (`user:pass@host`) & unsanitized `ext` suffix in direct file paths | Low | Confirmed (open) | `core/security/ssrf.py` (lines 133-197), `core/providers/ytdlp_adapter.py` (lines 1216-1217), `core/providers/direct_media_adapter.py` (lines 197-198) |
| **SEC-009** | Missing lockfile & unpinned upper bounds; vulnerability scanning blocked offline | Medium (Informational/Hardening) | Confirmed (lockfile gap); Unverified (CVE status) | `pyproject.toml` (lines 11-39) |

### PERF (Performance Audit Report)

| ID | One-line Description | Severity | Status | Primary File(s) |
|---|---|---|---|---|
| **PERF-001** | 15-minute cache wipe eliminates L1/L2 cache hit benefits | Critical (Latency/Bandwidth Impact) | Confirmed (open) | `workers/cleanup_worker.py` (lines 93-105, 146-151), `bot/main.py` (line 219) |
| **PERF-002** | `welcome_banner.jpg` re-uploaded from disk on every `/start` & blocking pre-response notifications | High | Confirmed (open) | `bot/handlers/start_help.py` (lines 168-179, 207-208, 424-472) |
| **PERF-003** | `AdminRepository.get_stats_24h()` performs 12 sequential SQL round-trips & telemetry runs blocking `rglob` | Medium | Confirmed (open) | `database/repositories/admin_repo.py` (lines 19-73), `bot/services/system_telemetry.py` (lines 152-203, 242) |
| **PERF-004** | `TeraboxProvider.download()` resolves all folder file `dlink`s and tears down HTTP clients between phases | Medium | Confirmed (open) | `core/providers/terabox_provider.py` (lines 1277-1341, 1422-1436, 1592-1598) |
| **PERF-005** | `YtDlpAdapter` unnecessary `inspect_ytdlp_js_capabilities()` `shutil.which` + `find_spec` checks on every call | Low | Confirmed (open) | `core/providers/ytdlp_adapter.py` (lines 199-212, 741), `core/security/cookies.py` (line 102) |
| **PERF-006** | Serial progress pub/sub edits, synchronous `openpyxl` workbook generation, and uncached Chromium cold starts | Medium | Confirmed (open) | `bot/main.py` (lines 111-128), `bot/handlers/admin.py` (line 989), `core/providers/browser_adapter.py` (lines 144-157) |
| **PERF-007** | `MediaCacheRepository.get_entry()` performs write `UPDATE` on every L2 cache read & synchronous `os.utime`/`disk_usage` checks | Low | Confirmed (open) | `database/repositories/cache_repo.py` (lines 27-37) |

### REL (Reliability and DevOps Report)

| ID | One-line Description | Severity | Status | Primary File(s) |
|---|---|---|---|---|
| **REL-001** | Non-reliable queue (`LPUSH`/`BRPOP`) causes silent job loss & infinite hung user messages on crash/`SIGKILL` | High | Confirmed (open) | `core/queue/job_queue.py` (lines 149-195), `workers/processing_worker.py` (lines 1098-1121), `deploy/systemd/mediasaveo-processing@.service` (lines 16-17) |
| **REL-002** | Blocked worker threads outlive `asyncio.wait_for` timeouts & shutdown cancellation | High | Confirmed (open) | `core/providers/ytdlp_adapter.py` (lines 901-904, 1391-1394), `workers/processing_worker.py` (lines 1114-1121) |
| **REL-003** | `ENABLE_TMPFS_WORKSPACE=true` risks system RAM exhaustion (`/dev/shm` OOM) on Linux VPS | High | Confirmed (open) | `core/processing/workspace.py` (lines 53-71), `.env.example` (line 52), `deploy/systemd/mediasaveo-processing@.service` (line 20) |
| **REL-004** | Database & Redis connection pool multiplication across 9 processes | Medium | Confirmed (open) | `core/config.py` (lines 65-75), `database/session.py` (lines 87-150), `deploy/systemd/README.md` (lines 23-37) |
| **REL-005** | Docker Compose drift, missing healthchecks (`polling` mode/workers), and missing disk/backup automation | Medium | Confirmed (open) | `deploy/docker/docker-compose.yml` (lines 38-99), `deploy/docker/Dockerfile.bot` (lines 6-12), `deploy/systemd/mediasaveo-bot.service` (lines 1-23) |
| **REL-006** | `Telethon` session file shared across 4 `processing` workers & `auto_delete` dual-deletion noise | Medium | Confirmed (open) | `core/delivery/mtproto_client.py` (line 110), `workers/processing_worker.py` (lines 340-364) |

### Informal / Cross-referenced IDs (not formal findings in their own report)

| ID | One-line Description | Referenced In |
|---|---|---|
| **BUG-015** | `TeraboxProvider._fetch_share_info` suppresses `SSRFError` via `contextlib.suppress(httpx.HTTPError, SSRFError)` instead of failing fast | FEATURE-INVENTORY.md (line 140) — mentioned only in passing; no dedicated entry in BUGS report |
| **BUG-016** | MTProto returns `(None, doc_id)` — no Bot-API `file_id` captured or cached for `>50 MB` uploads, `reply_markup` dropped | FEATURE-INVENTORY.md (line 183) — appears to be the same as BUG-014's MTProto half, but labeled BUG-016 in Feature Inventory |
| **BUG-012b** | `pop_due_autodeletes()` removes Redis entries before `bot.delete_message()` succeeds | FEATURE-INVENTORY.md (line 188) — sub-label for the auto_delete half of BUG-012 |
| **SMART-01** | `<1s` `file_id` deduplication cache feature (broken by BUG-001) | BUGS-AND-DEBUGGING-REPORT.md (line 25) — referenced as a feature name, not a bug ID |
| **SMART-08** | Clip-trimming feature (`01:15-02:30`) implemented in `FFmpegProcessor` but never wired into intake/UI | FEATURE-INVENTORY.md (line 174) — referenced as a feature name, not a bug ID |

---

## 3. Remediation Phases (from PRIORITIZED-REMEDIATION-PLAN.md)

**Note:** The remediation plan explicitly states: "No code changes have been made. Proceed with remediation only after explicit user approval." No commits are claimed as implemented. The plan is entirely forward-looking.

### P0 — Critical Security & Data/Core-Flow Fixes (Fix Immediately)

1. **Fix 15-Minute Global Cache Wipe (BUG-001 / PERF-001)**
   - Files: `workers/cleanup_worker.py`, `database/repositories/cache_repo.py`, `tests/unit/test_zero_retention_purge.py`
   - Action: Stop calling `cache_repo.purge_all()` and `queue.purge_stale_cache_keys()` every 15 minutes

2. **Harden Outbound SSRF & DNS Rebinding Across Downloaders (SEC-001, SEC-002)**
   - Files: `core/security/ssrf.py`, `core/providers/direct_media_adapter.py`, `core/providers/webpage_fallback.py`, `core/providers/terabox_provider.py`, `core/providers/ytdlp_adapter.py`, `core/providers/gallery_adapter.py`, `deploy/systemd/*.service`
   - Action: Bind `httpx` connections to `target.pinned_ip`, enforce OS/cgroup egress denial, stop suppressing `SSRFError` in `TeraboxProvider._fetch_share_info`

3. **Restrict TeraBox Cookie Domain Scope (SEC-003)**
   - Files: `core/providers/terabox_provider.py` (lines 117-121)
   - Action: Replace substring matching with exact domain/suffix allowlist

4. **Require `WEBHOOK_SECRET` in Webhook Mode & Default Bind to `127.0.0.1` (SEC-004)**
   - Files: `core/config.py` (lines 40-44), `bot/main.py` (lines 154-188)
   - Action: Validate non-empty `webhook_secret` when `bot_mode == "webhook"`, default `webhook_host` to `"127.0.0.1"`

### P1 — High-Impact Functional Bugs, Concurrency Races & Safety Controls

5. **Fix `ForceJoinMiddleware` Dropping Referral Attribution (BUG-003)**
   - Files: `bot/middlewares/force_join.py`, `bot/handlers/start_help.py` (lines 574-609)

6. **Eliminate Shared Singleton Races in Workers (BUG-010, BUG-011, REL-006)**
   - Files: `core/providers/ytdlp_adapter.py`, `bot/services/delivery_transport.py`, `core/delivery/mtproto_client.py`, `core/delivery/router.py`

7. **Fix `direct_mode` Cancellation, `/status`, `/jobs`, and Missing `noplaylist` (BUG-006, BUG-007, BUG-008, SEC-007)**
   - Files: `bot/services/orchestrator.py`, `bot/handlers/urls.py`, `core/queue/job_queue.py`, `core/providers/ytdlp_adapter.py` (line 1358)

8. **Wire `media_cache` + `bot_username` into `bot/main.py` for Inline Mode (BUG-002)**
   - Files: `bot/main.py` (line 219), `bot/handlers/inline.py`

9. **Enforce Rate Limits Before Sending Status Messages, Enforce `User.is_banned`, and Wire Provider Disable/Circuit Breaker (SEC-006, BUG-004)**
   - Files: `bot/handlers/urls.py`, `bot/handlers/start_help.py`, `core/queue/job_queue.py`, `core/providers/registry.py`

### P2 — Reliability, Timeout/Retry Safety & Performance Optimizations

10. **Stop Retrying Hard Timeouts & Propagate Cancellation Into `yt-dlp`/`FFmpeg` (BUG-009, REL-002)**
11. **Disable Unsafe Default `/dev/shm` tmpfs for 2 GB Files & Tune DB/Redis Pools (REL-003, REL-004, REL-001)**
12. **Fix `auto_delete.py` Pop-Before-Delete Data Loss & Remove Duplicate In-Worker Sleep (BUG-012, REL-006)**
13. **Optimize Critical-Path Latency (PERF-002, PERF-003, PERF-004, PERF-006)**
14. **Harden DNS Fallback & Reject Embedded URL Credentials (SEC-005, SEC-008)**

### P3 — Supply Chain, Deployment Hygiene & Test Gates

15. **Decide & Wire Discovery/Browser Workers + MTProto `reply_markup`/`file_id` Caching (BUG-005, BUG-014)**
16. **Add Lockfile, `pip-audit` CI Gate, Align `Dockerfile.bot` & `docker-compose.yml`, Fix 48 Test `mypy` Errors (SEC-009, REL-005, BUG-014)**

**Commits claimed implemented: None.** The plan is entirely aspirational as of the audit date.

---

## 4. Explicitly-Stated Intentional Design Decisions

From ARCHITECTURE-AND-FLOW.md and other reports:

1. **15-minute cleanup sweep** — `cleanup_worker` runs every 900 seconds (15 minutes) to reap orphaned job directories, purge orphaned `jobs` rows, and (currently buggy) wipe all `media_cache` and `cache:*` keys. The 15-minute interval itself is a design choice, though the bug report questions whether the zero-retention purge is intentional or a leftover.

2. **Direct-download flow (direct_mode)** — `OrchestratorJobService.supports_direct_download` is hardcoded to `True` (`bot/services/orchestrator.py:31`), making all URLs bypass discovery/format-picker and go straight to `queue:process`. This is the active live flow.

3. **Polling-not-webhook default** — Default `BOT_MODE=polling` in `.env.example`. Webhook mode is available but not the default, and has security gaps (SEC-004).

4. **Single worker semaphore per process** — `processing_worker` uses `max_concurrent_jobs=3` asyncio semaphore per process instance. Multiple systemd instances (4 processing workers) provide horizontal scaling.

5. **Unused inline mode** — Inline mode (`@BotUsername <url>`) is implemented in code but broken (BUG-002) and not a primary user flow.

6. **Unused MTProto dump-chat** — `ADR-001` (referenced in `DECISIONS.md`) describes bridging MTProto uploads via `MTPROTO_DUMP_CHAT_ID` to obtain Bot-API `file_id`s, but this is not currently implemented. Direct Telethon upload without `file_id` caching is the current behavior (BUG-014 questions whether this is intentional).

7. **Unused discovery_worker and browser_worker** — Both workers exist in code and have systemd/Docker service definitions, but are never enqueued to in the live `direct_mode` flow.

8. **Strictly Bot-Token auth for MTProto (ADR-001)** — `Telethon` uses bot token authentication, not user account auth.

9. **Two-tier cache architecture** — Redis L1 + PostgreSQL L2 for `file_id` caching, with 7-day TTL on Redis and bypass for YouTube/Instagram/Pinterest.

10. **Safety auto-delete** — 60s auto-delete for non-core links, 3600s (1 hour) for TeraBox files, as a safety/anti-abuse measure.

---

## 5. Contradictions and Inconsistencies Between Reports

### A. BUG-014 vs BUG-016 labeling inconsistency
- **BUGS-AND-DEBUGGING-REPORT.md** lists **BUG-014** as covering both: (a) missing `reply_markup` and `file_id` caching on MTProto deliveries, and (b) `mypy` failure on `tests/`.
- **FEATURE-INVENTORY.md** labels the MTProto `file_id`/`reply_markup` issue as **BUG-016** (line 183), implying a separate bug ID that does not exist in the Bugs report. This is a numbering inconsistency between the two reports.

### B. BUG-012 vs BUG-012b sub-labeling
- **BUGS-AND-DEBUGGING-REPORT.md** lists **BUG-012** as covering two sub-issues: (a) TeraBox resolving all folder `dlink`s unnecessarily, and (b) `auto_delete` popping before deletion.
- **FEATURE-INVENTORY.md** refers to the auto_delete half as **BUG-012b** (line 188). The Bugs report does not use the "b" suffix.

### C. BUG-015: SSRF suppression in TeraBox
- **FEATURE-INVENTORY.md** mentions **BUG-015** (line 140) for `TeraboxProvider._fetch_share_info` suppressing `SSRFError`.
- **BUGS-AND-DEBUGGING-REPORT.md** does not have a BUG-015 entry at all. The SSRF suppression is mentioned in BUG-012's recommended solution but not given its own bug ID.
- **PRIORITIZED-REMEDIATION-PLAN.md** includes "Stop suppressing `SSRFError` in `TeraboxProvider._fetch_share_info`" under P0 item #2 (SEC-001/SEC-002), treating it as part of the SSRF hardening rather than a separate bug.

### D. PERF-006 vs BUG-013 overlap on `_progress_listener` and broadcast
- **BUGS-AND-DEBUGGING-REPORT.md BUG-013** covers: (1) `_progress_listener` sequential blocking & memory leak, (2) inline `execute_throttled_broadcast`, (3) `ref:claim` `tg://user?id=` failure.
- **PERFORMANCE-AUDIT-REPORT.md PERF-006** covers: (1) serial progress pub/sub edits, (2) synchronous `openpyxl` workbook generation, (3) uncached Chromium cold starts.
- The `_progress_listener` / serial progress edits issue is described in both reports with different framing (bug vs performance). The broadcast issue is in BUG-013 but not PERF-006; the `openpyxl` and Chromium issues are in PERF-006 but not BUG-013.

### E. SEC-006 vs BUG-004 overlap on `User.is_banned`
- **BUG-004** covers `ProviderCircuitBreaker`, `/disable_provider`, `/enable_provider`, AND `User.is_banned` as "unwired dead controls."
- **SEC-006** covers `User.is_banned` not being enforced AND missing rate limits on `/start`, commands, and inline queries.
- `User.is_banned` appears in both bug and security reports with different severity classifications (High in BUG-004, Medium in SEC-006).

### F. REL-006 vs BUG-011 overlap on MTProto session file
- **BUG-011** covers shared mutable `_last_message_ids` AND unlocked `BotTokenMTProtoUploader.start()` across concurrent worker jobs.
- **REL-006** covers the Telethon session file being shared across 4 processing workers AND `auto_delete` dual-deletion noise.
- The MTProto session lock issue is described in both reports. BUG-011 focuses on the concurrency race within a single worker process; REL-006 focuses on multi-process SQLite session file sharing.

### G. Zero-retention purge policy ambiguity
- **PRIORITIZED-REMEDIATION-PLAN.md** Question #1 explicitly flags this as unresolved: `tests/unit/test_zero_retention_purge.py` and `cleanup_worker.py` purge ALL `media_cache` and Redis `cache:*` keys every 15 minutes, while `processing_worker.py` (`enable_cache_persistence=True`) and `README.md` target a persistent `<1s` `file_id` cache. The report asks which policy is authoritative.

### H. `direct_mode` vs Discovery mode ambiguity
- **PRIORITIZED-REMEDIATION-PLAN.md** Question #2 flags this: `OrchestratorJobService.supports_direct_download` is hardcoded to `True`, skipping format selection, multi-video playlists, multi-file TeraBox folders, and `discovery_worker`/`browser_worker`. The report asks whether `direct_mode` should remain the default for all URLs or only for single-video quick links.

### I. MTProto caching / post-delivery buttons ambiguity
- **PRIORITIZED-REMEDIATION-PLAN.md** Question #3 flags this: `DECISIONS.md` (`ADR-001`) describes bridging MTProto uploads via `MTPROTO_DUMP_CHAT_ID` to obtain Bot-API `file_id`s, which is not currently implemented. The report asks whether `MTPROTO_DUMP_CHAT_ID` bridging should be implemented or if direct Telethon upload without `file_id` caching is intentional.

### J. Test suite passes but mypy on tests fails
- **TEST-RESULTS.md** shows: pytest passes (238 passed), but `mypy bot core workers database tests` FAILS with 48 errors in 9 test files.
- This means the documented `make typecheck` / `make check` quality gate (referenced in BUG-014) is broken, yet the test suite itself passes. The tests pass at runtime but fail static type checking.

Let me continue reading more files for the remaining focus areas:





Let me continue reading more files to complete the audit:



Let me check a few more critical areas:






Let me check a few more important areas:








I'll perform this read-only audit systematically. Let me start by exploring the repository structure and reading key files in parallel.

Let me read the deployment files and key configuration in parallel.

Now let me read the docker files, docs, backup, pyproject, and logging in parallel.

Let me check a few more critical areas:








Now let me read the docs and config, and start running git/verification commands in parallel.

Let me check a few more important areas:










Now let me read more files in parallel:



Let me verify commit ancestry and read the phase test files plus config backup settings.

I'll perform a comprehensive security audit of the Media Saveo Telegram bot repository. Let me start by exploring the codebase structure and then systematically investigate each security domain mentioned.

Let me check Python availability and read the master plan.

Now let me read the terabox and ytdlp adapters in chunks, plus the queue and worker files:






Now let me run the test suite. Starting with the `.venv` Python.

While tests run, let me check ruff and mypy in a separate terminal.

ruff and mypy are available. Let me run them. ruff check . and mypy. These could take a while. Let me run ruff first (fast). Let me also run mypy (slow). Let me run them in this new terminal sequentially.

Actually let me run ruff check . first.

ruff passes. Now run mypy. This may take a while. Let me run it.

Let me check mypy on production code only versus tests, then check pytest status.

Production code passes mypy cleanly. Tests have 76 mypy errors. Let me wait for pytest to finish.

Tests: **1 failed, 262 passed** on Python 3.15.2 (.venv). Let me investigate the failure and check the system Python.

The failing test passes in isolation — it's an order-dependent teardown issue on Python 3.15. System `python` (3.12) has no pytest. Let me inspect the security tests and the failing test.

Let me check `.env.example`, network-layer pinning coverage, and CI config.

No CI (.github missing). Makefile check target runs mypy on tests → which fails (76 errors). So `make check` would fail at typecheck.

Now, the SSRF network-layer enforcement. The grep found pinned_ip/verify_pinned_ip usages in tests, but no test exercising actual connection to pinned IP at network/transport layer (e.g., no test that the httpx transport binds to the pinned IP). Let me confirm by looking at core/network/dns_fallback.py and how validate_url result is used to open connections. Let me check whether there's a custom transport. Let me grep repo source (not tests) for pinned_ip usage.

Let me look at core/network/dns_fallback.py and how pinned IP is applied.

Actually, the task states: "uncovered security paths (SSRF enforcement at network layer, cancellation, concurrency, cache/cleanup)". I should assess whether these are covered. Let me check quickly.

Let me grep source for pinned_ip and how connections are made.

Let me also verify the phase tests actually validate fixes — I've read both, they do assert meaningful things.

Let me do a final set of checks:
1. grep pinned_ip in core (non-test)
2. check concurrency / cancellation test presence (grep for CancelledError, cancel in tests)
3. Read a bit of core/security/ssrf.py to confirm network pinning mechanism.

Let me run these.

I have a comprehensive picture now. Let me check the ssrf.py implementation lines around 200-300 to understand network-layer pinning mechanism (whether there is a transport pinning, or just verify_pinned_ip re-check). This is key for "SSRF enforcement at network layer".

Let me read core/security/ssrf.py around the relevant part.

Now I understand: `verify_pinned_ip` re-resolves and checks the pinned IP is still in the set, but it does not force the actual socket connection to use the pinned IP (no `local_address`/`source_address` binding, no custom transport that connects to the IP with the Host header). So this is a re-validation but not true "IP pinning" at the transport layer. In httpx/openai, connecting by hostname means a second DNS resolution by the OS could return a different IP (TOCTOU). The tests only validate the re-resolution logic with fake resolvers — no test asserts the actual connection binds to the pinned IP.

That's a legit security coverage gap to note.

I now have enough to write the report. Let me also quickly check admin.py for backup handling and the .env.example top lines for BOT_MODE/systemd. Already have enough.

Let me also double-check: the phase1 test reads `.env.example` — verified it exists with ENABLE_TMPFS_WORKSPACE=false. Good.

Also the phase1 test references `settings.job_temp_root == Path("/var/lib/mediasaveo/jobs")` — config default matches.

Now let me compile test counts by area:
- tests/unit: let me count files. From glob: unit files: test_bot_handlers, test_config, test_cookies, test_db_connect_retry, test_errors_and_contracts, test_force_join_and_ui, test_format_normalizer, test_hls_video_and_cookies_diagnostics, test_inline_mode_existing_users, test_logging, test_phase1_p0_security_and_stability, test_phase2_p1_performance_and_tracking, test_phase3_ui, test_phase4_cache_and_delivery, test_phase4b_images_and_albums, test_phase6_inline_and_admin, test_phase6_registry_and_breaker, test_phase7_architecture_and_hardening, test_pinterest_and_webpage_fallback, test_pipeline_performance_optimizations, test_redactor, test_scale_100k_hardening, test_speed_optimizations, test_stale_and_supersede, test_static_wait_ui_and_pg_backup, test_terabox_retention_and_admin_telemetry, test_upgrades_snake_audio_admin_safety, test_url_normalizer, test_vps_deploy_and_tracing, test_zero_retention_purge = 30 files
- tests/integration: test_browser_adapter_and_worker, test_direct_media_adapter, test_ffmpeg_processor, test_gallery_adapter, test_phase4_queue_and_workers, test_referral_system, test_terabox_provider, test_ytdlp_adapter = 8 files
- tests/security: test_ssrf, test_browser_ssrf = 2 files

Total test files = 40 (plus __init__.py files). 262 passed + 1 failed = 263 tests (222 test functions counted by grep across 41 files — the discrepancy vs 263 collected is due to parametrization; 222 grep matches includes __init__.py? no. Actually grep found 222 occurrences across 41 files — that includes test functions but parametrization multiplies at runtime to 263). Fine.

Now the report. Let me be structured and factual, with file:line evidence.

Key deployment findings:
- systemd units: bot (Type=simple, User=codera1ex, WorkingDirectory=/home/codera1ex/MediaSaveo, EnvironmentFile=.env, ExecStart=.venv/bin/python -m bot.main, Restart=always, RestartSec=3, TimeoutStopSec=25, KillSignal=SIGTERM, NoNewPrivileges=true, PrivateTmp=true, LimitNOFILE=65536). No resource limits (no MemoryMax/CPUQuota) except LimitNOFILE. No [Install] hardening beyond WantedBy.
- Template units (@): browser@, discovery@, processing@. Non-template: bot.service, cleanup.service.
- cleanup.service: ReadWritePaths=/var/lib/mediasaveo/jobs; Restart=always.
- Note: cleanup is described as "Cleanup Worker" — a long-running service (Type=simple, Restart=always) that does periodic reaping internally; there is NO timer unit (.timer) — the README mentions "cleanup service/timer behavior" but no .timer file exists. So cleanup is a daemon, not a oneshot triggered by timer.
- No `UMask`, no `ProtectSystem`/`ProtectHome`, no `MemoryMax`, no `CPUQuota`, no `CapabilityBoundingSet`.
- EnvironmentFile references /home/codera1ex/MediaSaveo/.env — I should NOT print secrets. Keys referenced in README: BOT_MODE, WEBHOOK_URL, WEBHOOK_SECRET, DATABASE_URL, DB_POOL_SIZE, DB_MAX_OVERFLOW, REDIS_URL, REDIS_MAX_CONNECTIONS, JOB_TEMP_ROOT, ENABLE_TMPFS_WORKSPACE, JOB_TEMP_TTL_SECONDS, OPERATOR_COOKIES_PATH, OPERATOR_PO_TOKEN.
- deploy/docker: used only for local dev / bgutil? Actually docker-compose has postgres, redis, bot, worker-process, worker-cleanup, worker-browser. But the task says Docker used only for bgutil. Hmm. Let me check — the task claims "Docker is used only for bgutil." But the repo's docker-compose defines a full stack including postgres/redis/bot/workers. There's no bgutil in docker-compose. Let me verify whether bgutil is referenced anywhere. Let me grep for bgutil.

The task statement says Docker is used only for bgutil (a YouTube PO token provider typically). Let me grep for "bgutil" to be accurate. Also check Dockerfile.bot/browser don't mention bgutil. Let me grep.

Let me do a final grep for bgutil and potoken and also verify there's no .timer.

Also check .env.example for BOT_MODE etc — done.

Let me run the grep.

I have gathered all evidence. Here is the structured audit report.

---

# Media Saveo — Deployment/DevOps & Test-Coverage Audit (read-only)

Repo root: `c:\Users\kshit\fetchium` · Branch: `feat/terabox-adapter` · HEAD: `8f4bd27`

## A. Deployment & Operations

### A.1 systemd units (`deploy/systemd/`)
| Unit | Type | Template? | ExecStart | Notes |
|---|---|---|---|---|
| `mediasaveo-bot.service` | `simple` | no | `.venv/bin/python -m bot.main` | polling/webhook ingress |
| `mediasaveo-cleanup.service` | `simple` | no | `.venv/bin/python -m workers.cleanup_worker` | **long-running daemon, no `.timer`** |
| `mediasaveo-discovery@.service` | `simple` | **yes (`@`)** | `workers.discovery_worker` | scaled via `@1..N` |
| `mediasaveo-processing@.service` | `simple` | **yes (`@`)** | `workers.processing_worker` | scaled via `@1..N` |
| `mediasaveo-browser@.service` | `simple` | **yes (`@`)** | `workers.browser_worker` | Playwright |

Common to all units (evidence: each file lines ~6–21):
- `User=codera1ex`, `Group=codera1ex`, `WorkingDirectory=/home/codera1ex/MediaSaveo`
- `EnvironmentFile=/home/codera1ex/MediaSaveo/.env` (references the env **file path only**; keys live in it — see below, no secrets inspected)
- `Environment=PYTHONUNBUFFERED=1`
- `Restart=always`, `RestartSec=3` (bot/discovery/processing) or `5` (browser/cleanup)
- `TimeoutStopSec=25/30/20`, `KillSignal=SIGTERM`
- `NoNewPrivileges=true`, `PrivateTmp=true`, `LimitNOFILE=65536` (bot/discovery/processing/browser)
- `ReadWritePaths=/var/lib/mediasaveo/jobs` on **cleanup** (`mediasaveo-cleanup.service:20`) and **processing** (`mediasaveo-processing@.service:20`)
- `[Install] WantedBy=multi-user.target`

Observations / gaps:
- **No cleanup `.timer` unit exists** (`Glob deploy/systemd/*.timer` → none). The README's "cleanup service/timer behavior" is implemented as a self-looping daemon, not a timer; `Restart=always` covers it.
- **No resource limits** (no `MemoryMax`, `CPUQuota`, `TasksMax`, `LimitAs`). Only `LimitNOFILE` is set. The plan (§7.3) promised an `RLIMIT_AS ~1.5 GB` browser cap; the systemd path has none.
- **No sandbox hardening beyond `NoNewPrivileges`/`PrivateTmp`** — no `ProtectSystem`, `ProtectHome`, `CapabilityBoundingSet`, `UMask`, `RestrictAddressFamilies`.
- All units `After/Wants=network-online.target`.
- README (`deploy/systemd/README.md:35-37`) instructs scaling **2 discovery workers and 4 processing workers** (`mediasaveo-processing@{1..4}`) — this contradicts the task's stated "only ONE processing worker runs". The template units support N replicas.

Env keys referenced by README (`deploy/systemd/README.md:14-26`), names only: `BOT_MODE`, `WEBHOOK_URL`, `WEBHOOK_SECRET`, `DATABASE_URL`, `DB_POOL_SIZE`, `DB_MAX_OVERFLOW`, `REDIS_URL`, `REDIS_MAX_CONNECTIONS`, `JOB_TEMP_ROOT`, `ENABLE_TMPFS_WORKSPACE`, `JOB_TEMP_TTL_SECONDS`, `OPERATOR_COOKIES_PATH`, `OPERATOR_PO_TOKEN`. Actual `.env` was not read/printed.

### A.2 Docker (`deploy/docker/`)
- `Dockerfile.bot`: `python:3.12-slim`, non-root `appuser (10001)`, installs `ffmpeg`, `pip install .`, `CMD python -m bot.main` (no `[browser]` extra).
- `Dockerfile.browser`: `mcr.microsoft.com/playwright/python:v1.48.0-noble`, non-root `pwuser`, `pip install ".[browser]"` + `playwright install chromium`.
- `docker-compose.yml`: full stack (`postgres:16-alpine`, `redis:7-alpine`, `bot`, `worker-process`, `worker-cleanup`, `worker-browser` with `shm_size:1gb`/`mem_limit:1536m`/`cpus:1.0`), healthchecks on PG/Redis.
- **No `bgutil` service or reference exists anywhere in the repo** (grep for `bgutil` → 0 hits). The task premise "Docker is used only for `bgutil`" is **not supported by the repo**; `deploy/docker` describes a complete local/dev stack. Per `RUNBOOK.md`, production is native systemd (no Docker), and Docker is documented as the dev/local path (`RUNBOOK.md:26-48`).

### A.3 Docs
- `docs/RUNBOOK.md`: prerequisites (Python 3.12+, "tested on Python 3.15" line 4), env setup, local dev, **full Docker Compose stack**, registry refresh, Telegram smoke-test checklist. **No rollback, no restore procedure, no explicit health-check section.** `/healthz` is mentioned only in README webhook mode.
- `docs/DECISIONS.md`: 3 ADRs (Bot-Token MTProto, Telegram-only surface, strict layer separation). No ops content.
- `docs/TELEGRAM_BOT_MASTER_PLAN.md`: plan/spec (phases, security reqs, key schema). Provides intent (e.g., §7.4 auto-cleanup, §7.1 IP pinning) but not an runbook.
- **Contradiction:** `requires-python=">=3.12"` (`pyproject.toml:10`) and `python_version="3.12"` for mypy, but the venv actually used is **Python 3.15.2**.

### A.4 Backups
- `database/backup.py`: async `pg_dump` → streamed gzip; 7-file retention (`DEFAULT_BACKUP_RETENTION=7`, `prune_old_backups`); temp-file + atomic `replace`; timeout & cancellation handling kill the subprocess and clean temp; `parse_pg_dump_target` moves password to `PGPASSWORD` env (not in argv). Daily-cadence constants: `DAILY_BACKUP_INTERVAL_SECONDS=86400`, keys `backup:daily:last_run`, `backup:daily:lock`.
- Config (`core/config.py:58-59`): `backup_dir` default `/home/RAGHU/backups`, `backup_chat_id`. `.env.example:22-24`: `BACKUP_DIR=/home/RAGHU/backups`, `BACKUP_CHAT_ID=`.
- **No documented restore/rollback step** in RUNBOOK; backup is upload-to-Telegram + local retention only.

### A.5 pyproject / logging
- `pyproject.toml`: python `>=3.12`; deps pinned with ranges (aiogram<4, pydantic<3, sqlalchemy<3, yt-dlp[default]>=2025.10.22, telethon<2, etc.). ruff `line-length=100`, select `E,F,I,N,W,UP,B,SIM,RUF`. mypy `strict=true`. pytest `asyncio_mode=auto`, `testpaths=["tests"]`, `pythonpath=["."]`.
- `core/logging.py`: structlog; JSON or console renderer; ISO-UTC timestamps; `_redact_event_dict` passes every string value through `redact_sensitive_text`; `logging.basicConfig(stream=sys.stdout, force=True)`. **No log rotation / no file handler** (stdout only → relies on journald/external rotation). Level from settings (`LOG_LEVEL`), format from `LOG_FORMAT`.

---

## B. Testing & Verification

### B.1 Commands run — exact commands & results

| Command | Exit | Result |
|---|---|---|
| `.venv\Scripts\python.exe -m pytest -q` | **1** | **1 failed, 262 passed in 61.49s** |
| `.venv\Scripts\python.exe -m pytest tests/unit/test_pipeline_performance_optimizations.py::test_shared_http_client_and_head_shortlink_expansion -q` | 0 | `1 passed in 2.21s` (isolated) |
| `.venv\Scripts\python.exe -m ruff check .` | **0** | `All checks passed!` (ruff 0.17.6) |
| `.venv\Scripts\python.exe -m mypy bot core workers database tests` | **1** | `Found 76 errors in 13 files (checked 140 source files)` (mypy 1.20.2) |
| `.venv\Scripts\python.exe -m mypy bot core workers database` | 0 | `Success: no issues found in 95 source files` |
| `python -m pytest --version` | 1 | `No module named pytest` (system Python **3.12.10** has no pytest) |
| `git status` | 0 | branch `feat/terabox-adapter`, up to date with origin; **only untracked:** `audit/`; no modified files |
| `git log --oneline -30` | 0 | 30 commits listed (HEAD `8f4bd27`) |
| `git merge-base --is-ancestor <c> HEAD` (`e433ed7`,`25c8f99`,`2f66b33`,`8f4bd27`) | 0 each | **all four are ancestors of HEAD** |
| `git diff --check` | 0 | clean (no whitespace errors) |

### B.1.1 The failing test (full-run only)
```
FAILED tests/unit/test_pipeline_performance_optimizations.py::test_shared_http_client_and_head_shortlink_expansion
RuntimeError: Event loop is closed
  core\providers\webpage_fallback.py:75: in close_shared_http_client
      await _SHARED_HTTP_CLIENT.aclose()
  ... anyio → asyncio proactor_events.py:423 abort → base_events.py:832 call_soon → _check_closed: "Event loop is closed"
```
- Passes in isolation → **order-dependent / event-loop-teardown flake**, not a logic failure. Failure path is Windows `ProactorEventLoop` (Python 3.15) closing the loop while the module-level shared `httpx` client is torn down. Would not necessarily reproduce on Linux/systemd.

⚠️ Note on non-zero-exit commands: `mypy … tests` (exit 1) and `python -m pytest --version` (exit 1) are expected given the findings above, not tool crashes.

### B.2 Test inventory (40 test files: 30 unit / 8 integration / 2 security; 263 collected)
- **security/** (2 files): `test_ssrf.py` (7) — schemes, IP blocklist incl. CGNAT/metadata/IPv6/IPv4-mapped, DNS rebinding re-validation, redirect hops; `test_browser_ssrf.py` (3) — Playwright `route` abort for loopback/metadata/`file://`, heavy-resource blocking, allow public media.
- **unit/phase regressions** (14 files): `test_phase1_p0_security_and_stability.py` (7), `test_phase2_p1_performance_and_tracking.py` (7), `test_phase3_ui.py` (7), `test_phase4_cache_and_delivery.py` (6), `test_phase4b_images_and_albums.py` (4), `test_phase6_inline_and_admin.py` (2), `test_phase6_registry_and_breaker.py` (2), `test_phase7_architecture_and_hardening.py` (4), `test_scale_100k_hardening.py` (8), `test_pipeline_performance_optimizations.py` (4), `test_speed_optimizations.py` (10), `test_stale_and_supersede.py` (4), `test_zero_retention_purge.py` (3), `test_vps_deploy_and_tracing.py` (6).
- **unit/features** (16 files): handlers (12), config (5), cookies (5), db-connect-retry (4), errors/contracts (4), force-join+ui (10), format-normalizer (4), hls/cookies diagnostics (10), inline-existing-users (5), logging (3), redactor (3), url-normalizer (4), pinterest/webpage-fallback (4), static-wait+pg-backup (6), terabox-retention+admin-telemetry (4), upgrades/snake/audio/admin-safety (7).
- **integration/** (8 files): ytdlp_adapter (9), terabox_provider (11), ffmpeg_processor (8), browser_adapter_and_worker (5), gallery_adapter (3), direct_media_adapter (3), phase4_queue_and_workers (3), referral_system (3).

### B.3 Coverage assessment / gaps
Strong: SSRF static validation + rebinding re-check, provider adapters, cache/cleanup/retention, backup parsing, redaction/logging, Phase-1/Phase-2 regressions, ban/rate-limit ordering.

Weak / missing:
1. **SSRF not tested at the network layer.** `core/security/ssrf.py:280 verify_pinned_ip` only *re-resolves* and confirms `pinned_ip ∈ resolved_set`; callers re-run it before connecting (`direct_media_adapter.py:93/193/204`, `terabox_provider.py:513/1016/1561`, `ytdlp_adapter.py:1351`, `webpage_fallback.py:476`). There is **no mechanism or test** forcing the socket to connect to the pinned IP (no `source_address`/custom transport binding, no `Host`-header rewriting) — so the plan's §7.1.3 "IP pinning into the httpx transport" is not evidenced, and the real OS-level TOCTOU between validation and connect is untested. All SSRF tests inject fake resolvers; the real `default_dns_resolver` is never exercised.
2. **mypy gate fails on tests** (76 errors / 13 files). `make typecheck`/`make check` (`Makefile:7-13`) and the RUNBOOK gate `mypy bot core workers database tests` (`RUNBOOK.md:35`) **fail**. Errors are in tests only (production `bot core workers database` is clean). Examples: `test_stale_and_supersede.py:50` `_FakeQueueRedis.set is not valid as a type`; many `Unused "type: ignore"` (e.g. `test_phase1…:205/242/626/643/660/724/758`); `test_scale_100k_hardening.py:119` `Pool has no attribute "size"`.
3. **No CI** (`.github/` absent) — all gates are manual, and currently red on mypy-tests.
4. **Shutdown/graceful-termination untested.** systemd relies on `KillSignal=SIGTERM` + `TimeoutStopSec`; no test covers the bot/worker SIGTERM lifecycle or in-flight-job recovery.
5. **Run target mismatch:** suite runs only on Python 3.15.2 (`.venv`); the declared minimum `requires-python>=3.12` is never tested (system 3.12 has no pytest).
6. **Flaky in full run:** 1 order-dependent failure (§B.1.1) — a green suite is not currently reproducible on this Windows/py3.15 host.
7. **Mock fidelity:** in-memory Redis fakes implement a reduced subset (`_InMemoryRedis.eval` at `test_phase1…:126` is a simplified non-atomic counter; no real pub/sub ordering), so atomicity/locking semantics of real Redis are not validated. Cancellation/concurrency *is* covered in Phase-2 (`test_phase2…:600-717` CancelledError + subprocess kill) and Phase-4, but only with mocked/one-worker assumptions.

---

## C. Previous Remediation Verification

- **Commits are ancestors of HEAD** (all `git merge-base --is-ancestor … HEAD` exit `0`):
  - `e433ed7` fix: phase 1 p0 security and stability hardening
  - `25c8f99` perf: phase 2 p1 cache, tracking, timeout hardening
  - `2f66b33` feat: static please-wait UI + automated postgres backups
  - `8f4bd27` feat: gated inline mode (current HEAD)
- **`tests/unit/test_phase1_p0_security_and_stability.py`** (7 tests) — real, meaningful assertions:
  - BUG-003 force-join preserves referral (asserts pending-ref key set/cleared, `register_start_and_apply_referral` called with `referrer_id`, 2-way notify to `chat_id==777`, self-referral rejected).
  - SEC-003 TeraBox cookie hostname allowlist (asserts cookies sent only to allowlisted hosts, `None` for lookalike domains).
  - REL-003 temp workspace off tmpfs (asserts `enable_tmpfs_workspace is False`, `job_temp_root`, reads `.env.example` and the processing/cleanup units for absence of `/dev/shm`).
  - BUG-007 yt-dlp `noplaylist=True`/`playlist_items="1"` + proxy preserved on retry.
  - BUG-010 concurrency: concurrent `AiogramDeliveryTransport`/`BotTokenMTProtoUploader`/`YtDlpAdapter` produce isolated message IDs/titles; MTProto `start()` called once (`start_calls==1`).
  - BUG-004/SEC-006 ban + rate-limit ordering + admin provider disable enforced across orchestrator **and both workers** (asserts `eval_calls==1`, rate-limit reply text, disabled-provider error, re-enable clears set).
  - SEC-001 SSRF guards inside yt-dlp `urlopen`/extracted-format URLs and gallery-dl output (asserts `SSRF_BLOCKED` / `UNSAFE_DESTINATION`).
- **`tests/unit/test_phase2_p1_performance_and_tracking.py`** (7 tests) — real assertions:
  - BUG-001/PERF-001 cleanup reaps disk but preserves `file_id` cache (asserts TTL `14*86400`, `purge_all` explicitly asserted **not** awaited); BUG-012/PERF-004 TeraBox resolves only 1 dlink (`len(dlink_calls)==1`) + pooled client reuse/close, safe auto-delete keeps transient failures acks terminal; PERF-002 `/start` banner `file_id` cache hit/invalidation + non-blocking alerts (`elapsed < 0.15`); BUG-006/008/009/REL-002 direct-mode status/cancel, progress-listener coalescing (exactly 1 terminal edit), hard-timeout no-retry + workspace cleanup + `TIMED_OUT` status + subprocess kill on cancel.

**Verdict:** The Phase-1/Phase-2 remediation tests are genuine regression tests that exercise the fixed code paths and assert on observable behavior (call args, keys, error codes, timing, absence of side effects) — they are not vacuous. However, they validate the fixes at the **unit/mock layer only**: the SSRF fix from Phase 1 is verified via fake resolvers (no real network-pinning enforcement test), and mypy-on-tests and CI gates remain unresolved.

---

## Summary of notable findings
1. Production systemd path has **no resource limits and no cleanup `.timer`** (cleanup is a daemon).
2. **No `bgutil` anywhere**; Docker Compose is a full dev stack, not a bgutil-only helper — task premise not matched by repo.
3. **No rollback/restore documentation**; no health-check section in RUNBOOK.
4. **Test suite: 262 passed / 1 failed (1 order-dependent event-loop flake; passes in isolation) on Python 3.15.2.**
5. **`mypy … tests` fails (76 errors/13 files)**; production code is clean; **no CI**.
6. **SSRF is validated but not enforced at the network layer**, and that gap is untested.
7. Phase-1/Phase-2 remediation commits are ancestors of HEAD and their tests meaningfully assert the fixes.

I will complete the audit by examining the remaining key areas, then compile all findings into a structured markdown report as requested.


Now let me read more files to investigate the remaining areas:



Let me continue reading the remaining key files:





Let me read the key security files systematically to perform the audit:


Error: {"code":993,"message":"stream interrupted: upstream call timeout after 1200s"}

---

**User**

Continue

**Assistant**

Four subagents failed to return results. Let me re-dispatch them in smaller batches.

I'll conduct a thorough technical audit of the Media Saveo bot. Let me start by exploring the repository structure and then dive into each component systematically.

I'll conduct a thorough security audit of the Media Saveo Telegram bot. Let me start by exploring the repository structure and then systematically investigate each area.

Let me focus on the project source files (excluding .venv and .agents):


Let me focus on the project source files (excluding .venv) and start reading the critical security files:


Now let me read the core config, logging, and the various providers/adapters to understand how SSRF validation is enforced at the network layer:



Now let me read the ytdlp adapter in parts, the browser adapter, webpage_fallback, and the auth/access control files:



Now let me read the workers and other core components in parallel:


Now let me read the key provider, queue, and handler files:



Now let me read the remaining provider adapters and other key files:



Let me continue reading the remaining critical files:




Let me continue reading more key files:



Now let me read the remaining critical files: referral_repo, user_repo, force_join, database repositories, mtproto_client, workspace, and the ytdlp adapter download section:





Let me continue reading more critical files:






Now let me read the remaining critical files: the ytdlp download section, workspace, database repositories, and admin handler:






Let me continue with more files:








Error: {"code":4008,"message":"Your requests have exceeded the quota."}

---

**User**

/compact 

**Assistant**

Error: {"code":4008,"message":"Your requests have exceeded the quota."}

---

