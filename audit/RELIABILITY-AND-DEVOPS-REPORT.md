# Media Saveo — Reliability and DevOps Readiness Report

**Audit Date:** 2026-12-02  
**Branch:** `feat/terabox-adapter` (HEAD `cf91c4b`)  
**Scope:** Crash recovery, restart behavior, graceful shutdown, DB/Redis pooling & reconnects, queue durability, `/dev/shm` & disk safety, observability, Docker Compose vs `systemd` parity, and production readiness verdict.

---

## Production-Readiness Verdict: **NOT READY FOR UNATTENDED HIGH-TRAFFIC PRODUCTION**

While the codebase has clean modular separation, structured logging, solid systemd templates, and strong basic error mapping, **5 operational blockers** prevent reliable production operation at scale today:
1. **Queue durability gap:** `LPUSH`/`BRPOP` loses in-flight jobs silently if a worker crashes or exceeds `TimeoutStopSec=30` (`SIGKILL`), and `direct_mode` writes no DB `Job` state so crashed downloads leave users with an infinitely frozen `"Downloading..."` message.
2. **Cache persistence nullified:** `cleanup_worker` deletes all `media_cache` and Redis `cache:*` keys every 15 minutes (**BUG-001**).
3. **`/dev/shm` tmpfs OOM risk on VPS:** `ENABLE_TMPFS_WORKSPACE=true` can fill Linux RAM (`/dev/shm`) with concurrent up-to-2 GB downloads (**REL-003**).
4. **DB connection multiplication:** 9 `systemd` processes x `(pool_size=5 + max_overflow=10)` = up to 135 Postgres connections (**REL-004**).
5. **Docker Compose vs `systemd` drift:** `docker-compose.yml` lacks `worker-discovery`, lacks container memory/CPU limits on `worker-process`/`bot`, and includes no TLS reverse proxy or backup automation.

---

## Findings

### REL-001: Non-Reliable Queue (`LPUSH`/`BRPOP`) Causes Silent Job Loss & Infinite Hung User Messages on Crash / `SIGKILL`
- **Severity:** High
- **Category:** Process Crash Recovery & Queue Durability
- **File & Line:** [core/queue/job_queue.py](file:///c:/Users/kshit/fetchium/core/queue/job_queue.py#L149-L195), [workers/processing_worker.py](file:///c:/Users/kshit/fetchium/workers/processing_worker.py#L1098-L1121), [deploy/systemd/mediasaveo-processing@.service](file:///c:/Users/kshit/fetchium/deploy/systemd/mediasaveo-processing@.service#L16-L17)
- **Relevant Code Evidence:**
  - `job_queue.py:190`: `self._redis.brpop([PROCESSING_QUEUE_KEY], timeout=timeout_seconds)` removes tasks immediately upon dequeue with no visibility-timeout / processing-list backup (`LMOVE` / Redis Streams `XREADGROUP` + `XACK`).
  - `mediasaveo-processing@.service:16`: `TimeoutStopSec=30`; `processing_worker.py:1116` waits `timeout=15.0` then cancels `in_flight` tasks.
  - Because `direct_mode` creates **no** PostgreSQL `Job` record (`orchestrator.py:501`), if `processing_worker` crashes (`OOM` / `SIGKILL`) or restarts mid-download, the user's Telegram status message stays frozen on `"Downloading... 42%"` forever and `active_jobs:user:<uid>` slot remains locked until its 2-hour TTL expires!
- **Realistic Impact:** Worker restarts or deploys drop active downloads with zero user error feedback and freeze user concurrency slots for up to 2 hours.
- **Safe Validation Steps:** Inspect `dequeue_processing()` (`job_queue.py:186-195`) and `run_processing_worker()` `finally` block (`processing_worker.py:1113-1126`).
- **Recommended Solution:** Move to Redis Streams (`XADD` / `XREADGROUP` / `XACK` / `XAUTOCLAIM` with dead-letter stream) or reliable list (`BRPOPLPUSH` / `BLMOVE` to `queue:process:inflight:<worker_id>`) so crashed/timed-out tasks are reclaimed or explicitly fail cleanly with a `"Server restarted; please resend link"` notification and `release_user_slot()`.
- **Dependencies / Risks:** Ensure reclaimed stale tasks honor `STALE_REQUEST_MAX_AGE_SECONDS` (emitting a clean `"Failed"` card rather than retrying ancient jobs indefinitely).
- **Status:** Confirmed.

---

### REL-002: Blocked Worker Threads Outlive `asyncio.wait_for` Timeouts & Shutdown Cancellation
- **Severity:** High
- **Category:** Graceful Shutdown & Resource Leaks
- **File & Line:** [core/providers/ytdlp_adapter.py](file:///c:/Users/kshit/fetchium/core/providers/ytdlp_adapter.py#L901-L904), [core/providers/ytdlp_adapter.py](file:///c:/Users/kshit/fetchium/core/providers/ytdlp_adapter.py#L1391-L1394), [workers/processing_worker.py](file:///c:/Users/kshit/fetchium/workers/processing_worker.py#L1114-L1121)
- **Explanation:** `YtDlpAdapter` executes `yt_dlp.YoutubeDL` in `asyncio.to_thread()`. Cancelling an `asyncio.Task` (on `/cancel`, supersede, timeout, or `SIGTERM`) does **not** terminate a running `to_thread` function or any child `ffmpeg`/`aria2c` process spawned synchronously by `yt-dlp`. Meanwhile `JobWorkspace.__aexit__` deletes the workspace directory underneath the still-running thread!
- **Realistic Impact:** Cancelled or timed-out `yt-dlp` threads keep saturating CPU, network, and the asyncio default threadpool executor until the transfer finishes or the systemd unit is `SIGKILL`ed.
- **Safe Validation Steps:** Inspect `asyncio.to_thread(self._download_sync, ...)` in `ytdlp_adapter.py:1392` + `_watch_cancel` in `processing_worker.py:559-582`.
- **Recommended Solution:** Pass a `threading.Event` cancel flag checked inside `yt-dlp`'s `progress_hooks` (raising `yt_dlp.utils.DownloadCancelled`) or execute `yt-dlp` via `asyncio.create_subprocess_exec` with explicit `proc.kill()` on timeout/cancel.
- **Dependencies / Risks:** Subprocess execution also isolates memory/FD leaks from `yt-dlp`/`curl_cffi`.
- **Status:** Confirmed.

---

### REL-003: `ENABLE_TMPFS_WORKSPACE=true` Risks System RAM Exhaustion (`/dev/shm` OOM) on Linux VPS
- **Severity:** High
- **Category:** Memory Limits & Disk/Storage Safety
- **File & Line:** [core/processing/workspace.py](file:///c:/Users/kshit/fetchium/core/processing/workspace.py#L53-L71), [.env.example](file:///c:/Users/kshit/fetchium/.env.example#L52), [deploy/systemd/mediasaveo-processing@.service](file:///c:/Users/kshit/fetchium/deploy/systemd/mediasaveo-processing@.service#L20)
- **Relevant Code Evidence:**
```python
# core/processing/workspace.py:60-71
if not use_tmpfs or not sys.platform.startswith("linux"):
    return configured_root
shm = Path("/dev/shm")
if not shm.is_dir() or not os.access(shm, os.W_OK | os.X_OK):
    return configured_root
...
if usage.free < min_free_bytes: # only checks 512 MB!
    return configured_root
return shm / "mediasaveo" / "jobs"
```
- **Explanation:** On Linux VPS hosts, `/dev/shm` defaults to **50% of physical RAM** and shares page cache with application RAM. Only checking `usage.free >= 512 MB` allows 4 `mediasaveo-processing@*` workers (`4 x 3 = 12` concurrent slots) to write up to 2 GB video files + 2 GB remuxed outputs simultaneously into `/dev/shm` RAM, triggering the Linux OOM killer on small/medium VPS instances!
- **Realistic Impact:** Kernel OOM kills bot, workers, or local Redis/DB processes when multiple large downloads run concurrently.
- **Safe Validation Steps:** Inspect `resolve_fast_temp_root()` (`workspace.py:53-71`) vs `MAX_FILE_SIZE_BYTES=2GB` and `systemd` 4 worker instances.
- **Recommended Solution:** Default `ENABLE_TMPFS_WORKSPACE=false` for 2 GB workloads (use fast SSD `/var/lib/mediasaveo/jobs`), or enforce `min_free_bytes >= max_file_size_bytes * 2` and file-size-aware routing (only small files `<= 100 MB` in tmpfs), plus add `MemoryMax=`/`MemoryHigh=` limits to `systemd` unit files and `deploy/docker/docker-compose.yml`.
- **Dependencies / Risks:** SSD I/O is fast enough for 50 MB–2 GB streaming without risking RAM OOM.
- **Status:** Confirmed.

---

### REL-004: Database & Redis Connection Pool Multiplication Across 9 Processes
- **Severity:** Medium
- **Category:** Database / Redis Connection Management
- **File & Line:** [core/config.py](file:///c:/Users/kshit/fetchium/core/config.py#L65-L75), [database/session.py](file:///c:/Users/kshit/fetchium/database/session.py#L87-L150), [deploy/systemd/README.md](file:///c:/Users/kshit/fetchium/deploy/systemd/README.md#L23-L37)
- **Explanation:** `systemd` runs 9 processes (`1 bot + 2 discovery + 4 processing + 1 browser + 1 cleanup`). With `DB_POOL_SIZE=5, DB_MAX_OVERFLOW=10` and `REDIS_MAX_CONNECTIONS=100`, worst-case connection usage is `9 x 15 = 135` PostgreSQL connections and `9 x 100 = 900` Redis connections — despite `discovery` and `browser` workers sitting idle and `cleanup_worker` needing only 1 connection!
- **Realistic Impact:** Can exhaust connection limits on managed Postgres (Neon) or Upstash/Redis tiers under bursts.
- **Recommended Solution:** Size pools per role (e.g., `bot` / `processing`: `pool_size=3, max_overflow=5`; `cleanup` / idle workers: `pool_size=1, max_overflow=2`; `REDIS_MAX_CONNECTIONS=20` per process), and disable unused `mediasaveo-discovery` / `mediasaveo-browser` until wired.
- **Status:** Confirmed.

---

### REL-005: Docker Compose Drift, Missing Healthchecks (`polling` mode / workers), and Missing Disk/Backup Automation
- **Severity:** Medium
- **Category:** Deployment Configuration & Observability
- **File & Line:** [deploy/docker/docker-compose.yml](file:///c:/Users/kshit/fetchium/deploy/docker/docker-compose.yml#L38-L99), [deploy/docker/Dockerfile.bot](file:///c:/Users/kshit/fetchium/deploy/docker/Dockerfile.bot#L6-L12), [deploy/systemd/mediasaveo-bot.service](file:///c:/Users/kshit/fetchium/deploy/systemd/mediasaveo-bot.service#L1-L23)
- **Explanation:**
  1. `docker-compose.yml` has no `worker-discovery` service (present in `systemd`), sets `mem_limit`/`cpus` only on `worker-browser` (none on `bot` or `worker-process`), defines no Docker `HEALTHCHECK` on `bot` or workers, and shares `job_temp` volume only with `worker-process` & `worker-cleanup` (`bot` doesn't mount `cookies.txt` unless added manually).
  2. `Dockerfile.bot` installs `ffmpeg` via apt, **not** `deno`/`node` or `aria2c`, so Docker deployments cannot solve YouTube JS n-challenges unless updated!
  3. `bot.main` exposes `/healthz` ONLY when `BOT_MODE=webhook` (no HTTP health endpoint or heartbeat file in `BOT_MODE=polling`, and no worker healthcheck beyond Redis key `runtime:heartbeat:*` which has no consumer/alerting).
  4. `deploy/systemd` sets `LimitNOFILE=65536`, `PrivateTmp=true`, `NoNewPrivileges=true` (good), but lacks `MemoryMax`, `CPUQuota`, `ProtectSystem=strict`, `IPAddressDeny=` (SSRF defense-in-depth), and automated `pg_dump` / `cookies.txt` permission checks.
  5. No automated alerting consumes `runtime:heartbeat:*`, disk free thresholds (`read_disk_storage`), or error rate spikes (`metrics:day:*:downloads_fail`).
- **Recommended Solution:** Align `docker-compose.yml` with active worker roles, add Node/Deno + `yt-dlp-ejs` to `Dockerfile.bot`, add resource limits & `HEALTHCHECK`s (checking Redis heartbeat freshness for workers and bot), document/automate PostgreSQL backups (`pg_dump` cron), and add low-disk / dead-worker alert checks in `cleanup_worker` -> `ADMIN_ALERT_CHAT_ID`.
- **Status:** Confirmed.

---

### REL-006: `Telethon` Session File Shared Across 4 `processing` Workers & `auto_delete` Dual-Deletion Noise
- **Severity:** Medium
- **Category:** Restart / Multi-Instance Reliability
- **File & Line:** [core/delivery/mtproto_client.py](file:///c:/Users/kshit/fetchium/core/delivery/mtproto_client.py#L110), [workers/processing_worker.py](file:///c:/Users/kshit/fetchium/workers/processing_worker.py#L340-L364)
- **Explanation:**
  1. All 4 `mediasaveo-processing@1..4` services share `WorkingDirectory=/home/codera1ex/MediaSaveo` and `MTPROTO_SESSION_NAME=mediasaveo_mtproto`, opening the same `mediasaveo_mtproto.session` SQLite file simultaneously (`sqlite3` locking errors).
  2. `_schedule_safety_autodelete()` both persists to Redis (`autodelete:messages` for `cleanup_worker`) AND creates an in-process `asyncio.sleep(3600)` task inside `processing_worker`, holding chat IDs/message IDs in RAM for 1 hour and causing duplicate `delete_message` API calls when both `processing_worker` and `cleanup_worker` fire.
- **Recommended Solution:** Use Telethon `MemorySession` for Bot-Token MTProto (re-auths cleanly without disk SQLite lock contention), and let `cleanup_worker` exclusively handle Redis-backed `autodelete:messages` deletions.
- **Status:** Confirmed.
