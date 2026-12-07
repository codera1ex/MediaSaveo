# Media Saveo — Architecture and Execution Flow

**Audit Date:** 2026-12-02  
**Repository Branch:** `feat/terabox-adapter` (HEAD `cf91c4b`)

---

## 1. Technology Stack

| Layer | Technologies & Versions (Verified in `.venv` & `pyproject.toml`) |
|---|---|
| **Language / Runtime** | Python 3.12+ (tested locally on Python `3.15.2`) |
| **Telegram Bot API** | `aiogram 3.34.0` + `aiohttp 3.14.5` (webhook server) |
| **MTProto (>50 MB – 2 GB)** | `Telethon 1.46.0` (strictly Bot-Token auth, `ADR-001`) |
| **Extraction** | `yt-dlp 2026.11.23`, `gallery-dl 1.32.21`, `httpx[socks] 0.29.0` (`socksio 1.0.0`), optional `playwright` + Chromium, optional `yt-dlp-ejs` + `deno`/`node`, optional `curl-cffi`, optional `aria2c` |
| **Media Processing** | External `ffmpeg` + `ffprobe` binaries (with optional `PIL` fallback) |
| **Primary Database** | PostgreSQL 16 via `SQLAlchemy 2.1.9` (`asyncio`) + `asyncpg 0.32.0` + `alembic 1.20.1` |
| **Cache / Queue / FSM** | Redis 7 via `redis 5.3.1` (`redis.asyncio`) |
| **Config & Logging** | `pydantic 2.14.4`, `pydantic-settings 2.16.3`, `structlog 24.4.0` |
| **Admin Reporting** | `openpyxl 3.1.5` (`.xlsx` group export) |
| **Quality / Tooling** | `pytest 8.4.2`, `pytest-asyncio 0.26.0`, `ruff 0.17.6`, `mypy 1.20.2` |

---

## 2. Entry Points & Runtime Services

Media Saveo is split into 5 independent process entry points (defined in `deploy/systemd/*.service` and partially in `deploy/docker/docker-compose.yml`):

1. **`bot.main` (`mediasaveo-bot.service`, Docker `bot`):**
   - Runs `aiogram 3` Dispatcher in `polling` or `webhook` (`aiohttp` with `/healthz` and `WEBHOOK_PATH`).
   - Runs `_progress_listener()` background task subscribing to Redis Pub/Sub `progress_events` and driving `ThrottledProgressUpdater` message edits/deletions/error cards.
2. **`workers.processing_worker` (`mediasaveo-processing@.service`, Docker `worker-process`):**
   - Consumes `ProcessingTask` from Redis list `queue:process` (`BRPOP`) with `max_concurrent_jobs=3` asyncio semaphore.
   - Executes L1/L2 cache checks, single-flight coalescing, media downloads (`DirectMediaAdapter`, `TeraboxProvider`, `YtDlpAdapter`, `GalleryDlAdapter`, `webpage_fallback`), `FFmpegProcessor`, hybrid Bot API / MTProto delivery, safety auto-delete scheduling, telemetry, and workspace purge.
3. **`workers.discovery_worker` (`mediasaveo-discovery@.service`, NOT in `docker-compose.yml`):**
   - Consumes `DiscoveryTask` from Redis list `queue:discover` with `max_concurrent_discoveries=4`.
   - **Currently unused in live bot flow** because `OrchestratorJobService.supports_direct_download = True` skips `queue:discover` and enqueues directly onto `queue:process`.
4. **`workers.browser_worker` (`mediasaveo-browser@.service`, Docker `worker-browser`):**
   - Consumes `DiscoveryTask` from Redis list `queue:browser_discover` with `max_concurrent_contexts=2`, running Playwright Chromium + `handle_ssrf_route`.
   - **Currently unreachable** because nothing enqueues to `queue:browser_discover`.
5. **`workers.cleanup_worker` (`mediasaveo-cleanup.service`, Docker `worker-cleanup`):**
   - Polls Redis ZSET `autodelete:messages` every 5s to delete expired safety messages (`60s` / `3600s`).
   - Every 15 minutes (`900s`): reaps orphaned job directories older than `JOB_TEMP_TTL_SECONDS`, purges orphaned `jobs`, and **unconditionally purges all `media_cache` rows and Redis `cache:*` keys**.

---

## 3. End-to-End Request & Download Flow (Actual Runtime Behavior)

```mermaid
flowchart TD
    U["Telegram User / Group"] -->|"URL, /dl, /audio, /start, /refer"| TG["Telegram Cloud"]
    TG -->|"Polling / Webhook"| BOT["bot.main (aiogram 3 Dispatcher)"]
    BOT --> FJ["ForceJoinMiddleware (DM only, non-admin)"]
    FJ -->|"Member or Group"| HANDLER["bot/handlers/urls.py"]
    HANDLER -->|"Stale / Paused Check + URL Regex"| ORCH["OrchestratorJobService.enqueue_direct_download()"]
    ORCH -->|"Rate Limit + SSRF validate_url() + normalize_url()"| REDIS_Q["Redis: queue:process (LPUSH)"]
    ORCH -->|"Supersede old user jobs + release slots"| REDIS_S["Redis: cancel:* / active_jobs:user:*"]

    REDIS_Q -->|"BRPOP"| PW["workers.processing_worker"]
    PW -->|"1. Check Cache (non-YT/IG/Pin)"| CACHE["TwoTierMediaCache (Redis L1 + PG L2)"]
    CACHE -->|"Hit"| DELIV["HybridDeliveryRouter"]
    CACHE -->|"Miss"| SF["Redis Singleflight Lock"]
    SF --> ADAPTER["Provider Adapter (Direct / TeraBox / yt-dlp / gallery-dl)"]
    ADAPTER -->|"Media File"| WS["JobWorkspace (/dev/shm or /var/lib/mediasaveo/jobs)"]
    WS --> FFM["FFmpegProcessor (ffprobe + fast copy / transcode / audio / image)"]
    FFM --> DELIV
    DELIV -->|"<= 49 MB"| BAPI["AiogramDeliveryTransport (Bot API)"]
    DELIV -->|"49 MB - 2 GB"| MT["BotTokenMTProtoUploader (Telethon)"]
    BAPI -->|"Save file_id"| CACHE
    BAPI -->|"Schedule 60s/1h delete"| ADEL["Redis ZSET autodelete:messages + Worker Task"]
    MT --> ADEL

    PW -->|"ProgressEvent (Pub/Sub)"| R_PUB["Redis: progress_events"]
    R_PUB -->|"_progress_listener"| BOT
    BOT -->|"Throttled edit / delete / error card"| TG

    CW["workers.cleanup_worker"] -->|"Every 5s: delete expired msgs"| ADEL
    CW -->|"Every 15m: BUG wipes media_cache + cache:*"| CACHE
```

---

## 4. Discovery Mode Flow (Implemented in Code, Bypassed by `supports_direct_download=True`)

`bot/handlers/urls.py:268-416`, `bot/handlers/callbacks.py`, and `OrchestratorJobService.start_discovery()` / `enqueue_processing()` implement an interactive two-step flow:
1. Validate URL -> run synchronous `self._registry.discover_with_fallback()` **inside `bot.main` process** (note: NOT via `queue:discover`!) -> save `Job` + `MediaItem` rows in PostgreSQL.
2. Render paginated multi-item keyboard (5 items/page) or single-item format picker (`2160p`..`240p`, `MP3`, `M4A`, `Voice`, thumbnails).
3. Callback `cb:<token>` triggers `enqueue_processing()` onto `queue:process`, which `processing_worker` executes cleanly when `task.direct_mode == False` (including companion MP3/M4A delivery for videos).

Because `OrchestratorJobService.supports_direct_download` is hardcoded to `True` (`bot/services/orchestrator.py:31`), live bot intake never enters this discovery branch.

---

## 5. Redis Keyspace & PostgreSQL Schema

### 5.1 Redis Keys Observed in Code
| Key / Pattern | Data Type | TTL | Defined / Used In |
|---|---|---|---|
| `queue:discover` | List (`LPUSH`/`BRPOP`) | Persistent | [job_queue.py](file:///c:/Users/kshit/fetchium/core/queue/job_queue.py), [discovery_worker.py](file:///c:/Users/kshit/fetchium/workers/discovery_worker.py) |
| `queue:browser_discover` | List (`LPUSH`/`BRPOP`) | Persistent | [job_queue.py](file:///c:/Users/kshit/fetchium/core/queue/job_queue.py), [browser_worker.py](file:///c:/Users/kshit/fetchium/workers/browser_worker.py) |
| `queue:process` | List (`LPUSH`/`BRPOP`) | Persistent | [job_queue.py](file:///c:/Users/kshit/fetchium/core/queue/job_queue.py), [processing_worker.py](file:///c:/Users/kshit/fetchium/workers/processing_worker.py) |
| `progress_events` | Pub/Sub Channel | N/A | [job_queue.py](file:///c:/Users/kshit/fetchium/core/queue/job_queue.py), [main.py](file:///c:/Users/kshit/fetchium/bot/main.py) |
| `active_jobs:user:<uid>` | Set | `7200s` | [job_queue.py](file:///c:/Users/kshit/fetchium/core/queue/job_queue.py) |
| `ratelimit:user:<uid>` | String (counter) | `user_rate_limit_window_seconds` (`60s`) | [job_queue.py](file:///c:/Users/kshit/fetchium/core/queue/job_queue.py) |
| `cancel:<job_id>` | String (`"1"` / `"superseded"`) | `7200s` | [job_queue.py](file:///c:/Users/kshit/fetchium/core/queue/job_queue.py) |
| `singleflight:<hash>:<sig>` | String (`job_id`) | `singleflight_lock_ttl_seconds` (`120s`) | [job_queue.py](file:///c:/Users/kshit/fetchium/core/queue/job_queue.py) |
| `cache:fileid:<hash>:<sig>` | String (JSON) | `7 days` (wiped every 15m by cleanup bug) | [media_cache.py](file:///c:/Users/kshit/fetchium/core/cache/media_cache.py), [cleanup_worker.py](file:///c:/Users/kshit/fetchium/workers/cleanup_worker.py) |
| `cache:discovery:<hash>` | String (JSON) | `900s` (wiped every 15m) | [job_queue.py](file:///c:/Users/kshit/fetchium/core/queue/job_queue.py) |
| `cache:redirect:<hash>` | String (URL) | `3600s` (wiped every 15m) | [job_queue.py](file:///c:/Users/kshit/fetchium/core/queue/job_queue.py), [webpage_fallback.py](file:///c:/Users/kshit/fetchium/core/providers/webpage_fallback.py) |
| `cb:<tok>`, `lock:cb:<tok>`, `cb_job:<job_id>` | String / Set | `1800s` (`900s` alt) / `3s` lock | [callback_store.py](file:///c:/Users/kshit/fetchium/bot/services/callback_store.py) |
| `autodelete:messages` | ZSET (score = epoch) | Persistent | [auto_delete.py](file:///c:/Users/kshit/fetchium/core/delivery/auto_delete.py) |
| `bot:paused` | String (`"1"`) | Persistent | [maintenance.py](file:///c:/Users/kshit/fetchium/bot/middlewares/maintenance.py) |
| `adm:bc:<token>` | String (`<admin_id>:<body>`) | `600s` | [admin.py](file:///c:/Users/kshit/fetchium/bot/handlers/admin.py) |
| `fj:member:<chan>:<uid>` | String (`"1"` / `"0"`) | `30s` | [force_join.py](file:///c:/Users/kshit/fetchium/bot/services/force_join.py) |
| `runtime:started_at:<comp>`, `runtime:heartbeat:<comp>` | String | None / `30s` | [job_queue.py](file:///c:/Users/kshit/fetchium/core/queue/job_queue.py) |
| `metrics:day:<YYYY-MM-DD>:*`, `metrics:net:recent_speed` | Set / String | `48h` / `1h` | [metrics.py](file:///c:/Users/kshit/fetchium/core/metrics.py) |
| `fsm:*` | `aiogram` `RedisStorage` | Default aiogram | [dispatcher.py](file:///c:/Users/kshit/fetchium/bot/dispatcher.py) |

### 5.2 PostgreSQL Tables & Migrations
Three Alembic migrations define 9 tables (`20261130_0001`, `20261202_0002`, `20261202_0003`):
- `users`, `referrals`, `star_transactions`, `telegram_groups`, `jobs`, `media_items`, `media_cache`, `provider_registry`, `provider_health_events`, `admin_audit_logs` (total 10 tables in `database/models.py`).
- **Note:** `provider_registry` and `provider_health_events` remain empty unless populated manually; `jobs` and `media_items` are skipped in `direct_mode` and purged on completion/cleanup in discovery mode.
