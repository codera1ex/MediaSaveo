# Media Saveo — Complete Security Audit Report

**Audit Date:** 2026-12-02  
**Branch:** `feat/terabox-adapter` (HEAD `cf91c4b`)  
**Scope:** Defensive code-level security review covering Sections A–G (Secrets, Telegram Bot Security, URL/Downloader SSRF, File/Media Handling, Application Security, Abuse Prevention, Supply Chain).

---

## Executive Summary

Media Saveo implements strong baseline defenses in several areas:
- All secrets are strictly externalized to `.env` / environment variables (`.gitignore` excludes `.env`, `*.session`, `cookies.txt`, and zero secrets were found in Git history).
- Admin commands and callbacks enforce `ADMIN_USER_IDS` via `AdminOnlyFilter` + per-handler checks and write `admin_audit_logs`.
- Callback tokens use 72-bit `secrets.token_urlsafe(9)` stored server-side with `user_id` ownership verification.
- Subprocesses (`FFmpeg`, `gallery-dl`, `yt-dlp`) use `asyncio.create_subprocess_exec` or Python API without `shell=True`, with `restrictfilenames=True`, `exec_cmd=None`, and `JobWorkspace` path traversal guards.
- Admin Excel export sanitizes formula-injection prefixes (`=`, `+`, `-`, `@`, `\t`, `\r`).

However, **critical and high-severity gaps** exist in SSRF enforcement across subprocess downloaders (`yt-dlp`, `gallery-dl`), DNS rebinding protection (`pinned_ip` is verified before `httpx` runs, never bound to actual sockets), webhook authentication defaults, TeraBox cookie domain scoping, DNS fallback integrity, and concurrency/rate-limit enforcement.

---

## Section A — Secrets & Credentials

- **Git Tracking & History Check (`git ls-files` & `git log --all`):** Clean. `.env`, `cookies.txt`, and `*.session` have never been committed.
- **Hardcoded Secrets Scan (`git grep`):** Clean across `bot/`, `core/`, `workers/`, `database/`, `deploy/`. Placeholder values in `.env.example` and `docker-compose.yml` (`change_me_strong_password`) are flagged in `core/delivery/mtproto_client.py` (`validate_mtproto_credentials`).
- **Log Redaction ([redactor.py](file:///c:/Users/kshit/fetchium/core/security/redactor.py#L49-L78), [logging.py](file:///c:/Users/kshit/fetchium/core/logging.py#L59-L67), [ytdlp_adapter.py](file:///c:/Users/kshit/fetchium/core/providers/ytdlp_adapter.py#L310-L315)):** Redacts query keys (`token`, `sig`, `key`, `auth`, `password`, `cookie`, `x-amz-*`) and embedded URL userinfo. Note minor gap in `_SENSITIVE_QUERY_KEYS` / `_YtdlpCallLogger._scrub`: `proxy` auth credentials in `ydl_opts["proxy"]` are scrubbed by `_EMBEDDED_CREDS_PATTERN` if logged in a traceback/URL string, and error telemetry intentionally omits raw proxy strings (`has_youtube_proxy` / `redact_proxy_endpoint`).

---

## Findings

### SEC-001: Subprocess Extractors (`yt-dlp` and `gallery-dl`) Bypass SSRF Redirect and Manifest/Segment URL Validation
- **Severity:** Critical
- **Category:** C. URL and downloader security (SSRF)
- **File & Line:** [core/providers/ytdlp_adapter.py](file:///c:/Users/kshit/fetchium/core/providers/ytdlp_adapter.py#L807-L836), [core/providers/ytdlp_adapter.py](file:///c:/Users/kshit/fetchium/core/providers/ytdlp_adapter.py#L901-L904), [core/providers/ytdlp_adapter.py](file:///c:/Users/kshit/fetchium/core/providers/ytdlp_adapter.py#L1391-L1394), [core/providers/gallery_adapter.py](file:///c:/Users/kshit/fetchium/core/providers/gallery_adapter.py#L169-L179), [core/providers/gallery_adapter.py](file:///c:/Users/kshit/fetchium/core/providers/gallery_adapter.py#L285-L290)
- **Relevant Code Evidence:**
```python
# core/providers/ytdlp_adapter.py:807-810
def _extract_info_sync(self, url: str, opts: dict[str, Any]) -> dict[str, Any]:
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
```
```python
# core/providers/gallery_adapter.py:169-173
cmd = self._build_cmd(target_url, primary_flag="--dump-json", range_end=cap + 1)
returncode, stdout, stderr = await self._runner(cmd, self._timeout)
```
- **Explanation:** `validate_url()` only checks the initial user-submitted URL (plus `pin.it` shortlinks). Neither `YtDlpAdapter` nor `GalleryDlAdapter` intercepts HTTP `301`/`302`/`307`/`308` redirects, extracted `formats[].url`, `.m3u8` / `.mpd` playlist segment URIs, `#EXT-X-KEY` URLs, or gallery-dl extracted media URLs before `yt-dlp` / `gallery-dl` / `ffmpeg` / `aria2c` open outbound connections.
- **Realistic Impact:** A remote attacker can submit an `https://` URL on a public domain returning an HTTP 302 redirect, OpenGraph/HTML link, or HLS `.m3u8` playlist referencing loopback (`http://127.0.0.1:6379`, `http://127.0.0.1:5432`, `http://127.0.0.1:8080`), private RFC1918 subnets, or cloud metadata (`http://169.254.169.254/metadata/instance?api-version=2021-02-01` on Azure VPS), causing the worker to send internal HTTP requests or return internal files/metadata as downloaded media.
- **Safe Validation Steps:** Inspect `_base_ydl_opts()` in `ytdlp_adapter.py` and `_build_cmd()` in `gallery_adapter.py` to confirm no custom `yt-dlp` network handler, proxy allowlist, `--no-playlist`/redirect hook, or outbound OS/container network firewall blocks RFC1918/link-local egress.
- **Recommended Solution:**
  1. Enforce outbound network egress firewalling (e.g., Linux `iptables`/`nftables`/systemd `IPAddressDeny=10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 127.0.0.0/8 169.254.0.0/16 100.64.0.0/10 ::1/128 fc00::/7 fe80::/10` on worker units, or an internal SSRF-filtering forward HTTP/HTTPS proxy used by `yt-dlp`, `gallery-dl`, and Chromium).
  2. Disable `yt-dlp` `generic` playlist/HTML arbitrary downloads where unneeded or inject a custom `yt_dlp.networking.RequestHandler` that calls `validate_url()` synchronously on every request and redirect hop.
- **Dependencies / Risks:** Systemd `IPAddressDeny` requires Linux kernel cgroups v2 (standard on Ubuntu 24.04 LTS); using an SSRF forward proxy must exclude loopback/private CIDRs at socket `connect()` time and preserve `OPERATOR_YOUTUBE_PROXY_URL` chaining.
- **Status:** Confirmed.

---

### SEC-002: DNS Rebinding TOCTOU — Validated `pinned_ip` Is Never Bound to Actual HTTP / Browser Connections
- **Severity:** High
- **Category:** C. URL and downloader security (DNS Rebinding)
- **File & Line:** [core/security/ssrf.py](file:///c:/Users/kshit/fetchium/core/security/ssrf.py#L62-L72), [core/security/ssrf.py](file:///c:/Users/kshit/fetchium/core/security/ssrf.py#L221-L242), [core/providers/direct_media_adapter.py](file:///c:/Users/kshit/fetchium/core/providers/direct_media_adapter.py#L204-L208), [core/providers/webpage_fallback.py](file:///c:/Users/kshit/fetchium/core/providers/webpage_fallback.py#L476-L483), [core/providers/terabox_provider.py](file:///c:/Users/kshit/fetchium/core/providers/terabox_provider.py#L468-L482), [core/providers/browser_ssrf.py](file:///c:/Users/kshit/fetchium/core/providers/browser_ssrf.py#L48-L57)
- **Relevant Code Evidence:**
```python
# core/providers/direct_media_adapter.py:204-208
await verify_pinned_ip(target)
headers = build_request_headers(current_url)
async with client.stream(
    "GET", current_url, headers=headers, follow_redirects=False
) as resp:
```
```python
# core/providers/browser_ssrf.py:48-57
await validate_url(url, allow_non_standard_ports=allow_non_standard_ports)
...
await route.continue_()
```
- **Explanation:** `validate_url()` returns `ValidatedTarget(pinned_ip=...)` and `verify_pinned_ip()` re-queries DNS, yet **none** of the HTTP clients connect directly to `target.pinned_ip`. Both `httpx` (via `httpcore`) and Chromium perform their own fresh DNS resolution after `verify_pinned_ip` / `handle_ssrf_route` returns, violating `TELEGRAM_BOT_MASTER_PLAN.md` §7.1 (`SEC-03`: *"Pin the validated IP address directly into the `httpx` / `aiohttp` transport"*).
- **Realistic Impact:** An attacker operating an authoritative DNS server with `TTL=0` can return a public IP for `validate_url()` + `verify_pinned_ip()` and immediately return `127.0.0.1` or `169.254.169.254` when `httpx` or Chromium opens the socket milliseconds later.
- **Safe Validation Steps:** Search codebase for `.pinned_ip` (`git grep pinned_ip core/ bot/ workers/`) — `pinned_ip` is only read inside `ssrf.py`, never passed to `httpx`, `aiohttp`, or Chromium.
- **Recommended Solution:** Implement a custom `httpcore.AsyncNetworkBackend` (or `socket.getaddrinfo` per-request override/IP-rewriting transport with `sni_hostname=target.hostname` + `Host: target.hostname`) so `httpx` connects strictly to `target.pinned_ip`, paired with host/container `IPAddressDeny` egress firewall rules.
- **Dependencies / Risks:** TLS SNI (`extensions={"sni_hostname": ...}` in `httpcore`) and certificate hostname verification must remain enabled against `target.hostname`, not `pinned_ip`.
- **Status:** Confirmed.

---

### SEC-003: `TeraboxProvider` Sends Operator Cookies (`ndus`) Based on Arbitrary Substring Match in Hostname
- **Severity:** High
- **Category:** A/C. Credential & Downloader Security
- **File & Line:** [core/providers/terabox_provider.py](file:///c:/Users/kshit/fetchium/core/providers/terabox_provider.py#L64), [core/providers/terabox_provider.py](file:///c:/Users/kshit/fetchium/core/providers/terabox_provider.py#L117-L121), [core/providers/terabox_provider.py](file:///c:/Users/kshit/fetchium/core/providers/terabox_provider.py#L352-L378)
- **Relevant Code Evidence:**
```python
_TERABOX_CDN_KEYWORDS = ("terabox", "1024tera", "baidupcs", "dubox")
...
def _is_terabox_or_cdn_host(url: str) -> bool:
    host = (urlsplit(url).hostname or "").strip().lower().rstrip(".")
    if _host_matches_domain(host, _TERABOX_DOMAINS):
        return True
    return any(keyword in host for keyword in _TERABOX_CDN_KEYWORDS)
```
- **Explanation:** `_cookie_header_for_url()` attaches `OPERATOR_TERABOX_COOKIE` whenever `_is_terabox_or_cdn_host(target_url)` is True. Because `_is_terabox_or_cdn_host` checks substring containment (`keyword in host`), any host containing `"terabox"`, `"1024tera"`, `"baidupcs"`, or `"dubox"` anywhere (e.g., `terabox.attacker.example` or `not-dubox.evil.org`) qualifies.
- **Realistic Impact:** If any redirect hop or CDN `dlink` points to an attacker-controlled domain containing one of those substrings (or an untrusted mirror domain in `_TERABOX_DOMAINS` redirects to one), `TeraboxProvider` transmits the operator's live `Cookie` header (`ndus` session credential) to the third-party host.
- **Safe Validation Steps:** Inspect `_is_terabox_or_cdn_host("https://evil-terabox-collector.example/file")` -> evaluates to `True` and attaches `self._operator_terabox_cookie` in `_build_headers()`.
- **Recommended Solution:** Replace substring matching with a strict suffix allowlist of verified TeraBox API & official CDN root domains (e.g., exact suffixes `.terabox.com`, `.1024terabox.com`, `.baidupcs.com`, `.teraboxcdn.com`, etc.), and never send `OPERATOR_TERABOX_COOKIE` after cross-origin redirects to unverified CDN hosts unless required for that specific domain suffix.
- **Dependencies / Risks:** Need to collect all genuine TeraBox CDN suffixes observed in production (`d.terabox.com`, `data.1024tera.com`, `*.baidupcs.com`, `*.teraboxcdn.com`) before tightening so legitimate downloads do not 403.
- **Status:** Confirmed.

---

### SEC-004: Unauthenticated Webhook Mode Allowed When `WEBHOOK_SECRET` Is Blank (`0.0.0.0:8080`)
- **Severity:** High (when `BOT_MODE=webhook`)
- **Category:** B. Telegram bot security
- **File & Line:** [core/config.py](file:///c:/Users/kshit/fetchium/core/config.py#L40-L44), [bot/main.py](file:///c:/Users/kshit/fetchium/bot/main.py#L154-L160), [bot/main.py](file:///c:/Users/kshit/fetchium/bot/main.py#L165-L188)
- **Relevant Code Evidence:**
```python
# core/config.py:40-44
webhook_url: str | None = None
webhook_secret: SecretStr | None = None
webhook_host: str = "0.0.0.0"
webhook_port: int = Field(default=8080, ge=1, le=65535)
```
```python
# bot/main.py:154-159
secret = settings.webhook_secret.get_secret_value() if settings.webhook_secret else None
webhook_requests_handler = SimpleRequestHandler(
    dispatcher=dp,
    bot=bot,
    secret_token=secret,
)
```
- **Explanation:** `_run_webhook()` raises if `WEBHOOK_URL` is missing, but does **not** require `WEBHOOK_SECRET` to be set (nor enforce a minimum length). Furthermore, `WEBHOOK_HOST` defaults to `0.0.0.0` (all interfaces) instead of `127.0.0.1`.
- **Realistic Impact:** If an operator enables `BOT_MODE=webhook` without setting `WEBHOOK_SECRET`, `aiogram`'s `SimpleRequestHandler` skips verifying `X-Telegram-Bot-Api-Secret-Token`. Any attacker who discovers the webhook URL (or reaches `:8080` directly because it binds `0.0.0.0`) can POST forged Telegram `Update` JSON with `from.id` set to an `ADMIN_USER_IDS` value and execute `/broadcast`, `/pause`, `/deductstars`, `adm:groups_export`, or arbitrary SSRF/flood abuse.
- **Safe Validation Steps:** Test `Settings` with `BOT_MODE=webhook`, `WEBHOOK_URL=https://example.com/hook`, `WEBHOOK_SECRET=` — passes config validation and passes `secret_token=None` to `SimpleRequestHandler`.
- **Recommended Solution:** Add a Pydantic `@model_validator` in `Settings` requiring non-empty `webhook_secret` (`>= 16` chars, ideally 32+) whenever `bot_mode == "webhook"`, and change default `webhook_host` to `"127.0.0.1"` so external traffic must terminate TLS at Nginx/Caddy.
- **Dependencies / Risks:** Operators enabling `BOT_MODE=webhook` in Docker must explicitly set `WEBHOOK_SECRET` (and override `WEBHOOK_HOST=0.0.0.0` only inside a reverse-proxied Docker network).
- **Status:** Confirmed.

---

### SEC-005: Plaintext UDP DNS Fallback With Fixed Transaction ID (`0x1234`) & Global `socket.getaddrinfo` Monkey-Patch
- **Severity:** Medium
- **Category:** C. URL and downloader security
- **File & Line:** [core/network/dns_fallback.py](file:///c:/Users/kshit/fetchium/core/network/dns_fallback.py#L12-L99), [database/session.py](file:///c:/Users/kshit/fetchium/database/session.py#L102)
- **Relevant Code Evidence:**
```python
# core/network/dns_fallback.py:12-13, 54-67, 94-99
def _encode_dns_query(hostname: str, tx_id: int = 0x1234) -> bytes:
    header = struct.pack("!HHHHHH", tx_id, 0x0100, 1, 0, 0, 0)
...
    resp, _ = sock.recvfrom(2048)
    ips = _parse_a_records(resp)
...
socket.getaddrinfo = _getaddrinfo_with_fallback
```
- **Explanation:** `create_engine()` globally monkey-patches `socket.getaddrinfo`. When OS DNS raises `gaierror`, it falls back to unauthenticated UDP port 53 requests to `8.8.8.8`/`1.1.1.1` with a constant `tx_id = 0x1234`, does not check `resp[0:2]` against the transaction ID or verify peer address `(server, 53)`, and runs blocking synchronous socket I/O (`timeout=3.0` x 2 = up to 6s).
- **Realistic Impact:** An on-path or off-path attacker on untrusted/shared networks could spoof UDP DNS responses matching `tx_id = 0x1234` during OS DNS errors; additionally, non-existent hostnames sent by users trigger up to 6s synchronous UDP timeouts per lookup.
- **Safe Validation Steps:** Inspect `_encode_dns_query()` and `_resolve_via_public_dns()` in `core/network/dns_fallback.py`.
- **Recommended Solution:** Generate a random 16-bit `tx_id = secrets.randbits(16)` per query, validate `resp[:2]` and peer `(ip, port) == (server, 53)`, validate DNS `QR`/`RCODE`/question echo, and preferably restrict the fallback strictly to DB host resolution rather than monkey-patching `socket.getaddrinfo` process-wide.
- **Dependencies / Risks:** None; backward compatible if scoped to explicit DB connection helper.
- **Status:** Confirmed.

---

### SEC-006: `User.is_banned` Is Never Enforced & Missing Per-User / Global Rate Limits on `/start`, Commands, and Inline Queries
- **Severity:** Medium
- **Category:** E/F. Access control & Abuse prevention
- **File & Line:** [database/models.py](file:///c:/Users/kshit/fetchium/database/models.py#L44), [bot/handlers/urls.py](file:///c:/Users/kshit/fetchium/bot/handlers/urls.py#L212-L235), [bot/handlers/start_help.py](file:///c:/Users/kshit/fetchium/bot/handlers/start_help.py#L390-L445), [bot/handlers/inline.py](file:///c:/Users/kshit/fetchium/bot/handlers/inline.py#L36-L149), [core/queue/job_queue.py](file:///c:/Users/kshit/fetchium/core/queue/job_queue.py#L264-L278)
- **Relevant Code Evidence:**
  - `git grep is_banned`: `User.is_banned` is defined in `models.py` and filtered only in `UserRepository.list_broadcast_user_ids()`, never checked during intake, callbacks, or inline queries.
  - `bot/handlers/urls.py:212-235`: Sends `"Starting fast download..."` Telegram message **before** `enqueue_direct()` runs `_check_rate_limit_and_backpressure()`.
  - `core/queue/job_queue.py:274-278`: `INCR` followed by non-atomic `EXPIRE` (`if count == 1`), not a sliding window.
- **Explanation:**
  1. Banned users (`is_banned=True`) can still submit downloads, trigger referrals, and use inline queries.
  2. Rate limiting applies only inside `OrchestratorJobService` *after* sending a Telegram reply message (`urls.py:212`), allowing spammers to flood Bot API edits (`send_message` + `edit_message_text`), `/start` (which triggers admin DMs on every call!), `/refer`, and inline queries.
  3. Non-atomic `INCR` + `EXPIRE` can leave a Redis rate-limit key without a TTL on connection drop/restart between commands, permanently locking a user.
- **Realistic Impact:** A malicious user or botnet can trigger global Telegram `RetryAfter` flood-waits on the bot token (degrading service for all users), spam `ADMIN_ALERT_CHAT_ID`, or flood workers before rate limiting rejects.
- **Safe Validation Steps:** Trace `urls.py:212` -> `228` and inspect `check_user_rate_limit()` in `core/queue/job_queue.py`.
- **Recommended Solution:** Add a lightweight outer/inner rate-limit + ban-check middleware (using Redis Lua script for atomic `INCR` + `EXPIRE` or ZSET sliding window + short Redis negative cache for `is_banned`) *before* sending status messages, plus separate `/start` / admin-alert cooldown per `user_id` (e.g., 1 admin alert per new user or per 10m).
- **Dependencies / Risks:** Must exempt admins and avoid breaking unit tests that omit Redis.
- **Status:** Confirmed.

---

### SEC-007: Non-Atomic `try_acquire_user_slot` & Premature Slot Release Enable Concurrency Cap Bypass
- **Severity:** Medium
- **Category:** F. Abuse prevention (Resource exhaustion)
- **File & Line:** [core/queue/job_queue.py](file:///c:/Users/kshit/fetchium/core/queue/job_queue.py#L119-L133), [bot/services/orchestrator.py](file:///c:/Users/kshit/fetchium/bot/services/orchestrator.py#L149-L212), [workers/processing_worker.py](file:///c:/Users/kshit/fetchium/workers/processing_worker.py#L559-L630)
- **Relevant Code Evidence:**
```python
# core/queue/job_queue.py:128-132
current = int(await cast(Awaitable[int], self._redis.scard(key)))
if current >= max_concurrent:
    return False
await cast(Awaitable[int], self._redis.sadd(key, job_id))
```
- **Explanation:**
  1. `scard` + `sadd` is non-atomic (TOCTOU race across concurrent updates).
  2. `supersede_user_jobs()` calls `release_user_slot(user_id, old_job_id)` immediately at intake (`orchestrator.py:175, 208`), before the worker stops running the superseded job (`FFmpegProcessor` and `HybridDeliveryRouter` MTProto uploads are not cancelled by `_watch_cancel()`).
- **Realistic Impact:** Rapidly sending multiple 1–2 GB media links causes multiple heavy FFmpeg transcodes and MTProto uploads for the same user to run simultaneously across workers, exhausting CPU, `/dev/shm` tmpfs, or network bandwidth.
- **Safe Validation Steps:** Inspect `try_acquire_user_slot` and trace `supersede_user_jobs` vs `workers/processing_worker.py:559-850`.
- **Recommended Solution:** Make `try_acquire_user_slot` an atomic Redis Lua script (`SCARD` + `SADD` + `EXPIRE`), only release `active_jobs:user:<uid>` inside `processing_worker`'s `finally` block (once the job actually terminates), and extend `_watch_cancel()` to cover `FFmpegProcessor` subprocesses (`SIGTERM`->`SIGKILL`) and upload cancellation.
- **Dependencies / Risks:** Requires keeping a per-user active slot until superseded worker exits (e.g. `max_concurrent` >= 2 or immediate supersede queue limit).
- **Status:** Confirmed.

---

### SEC-008: `validate_url()` Permits Embedded URL Credentials (`user:pass@host`) & Unsanitized `ext` Suffix in Direct File Paths
- **Severity:** Low
- **Category:** C/D. URL & File security
- **File & Line:** [core/security/ssrf.py](file:///c:/Users/kshit/fetchium/core/security/ssrf.py#L133-L197), [core/providers/ytdlp_adapter.py](file:///c:/Users/kshit/fetchium/core/providers/ytdlp_adapter.py#L1216-L1217), [core/providers/direct_media_adapter.py](file:///c:/Users/kshit/fetchium/core/providers/direct_media_adapter.py#L197-L198)
- **Relevant Code Evidence:**
```python
# core/providers/ytdlp_adapter.py:1216-1217
ext = request.selected_format.ext or "mp4"
dest_path = workspace_dir / f"direct_stream.{ext}"
```
- **Explanation:**
  1. `validate_url()` does not reject URLs containing `parts.username` or `parts.password`, contradicting `TELEGRAM_BOT_MASTER_PLAN.md` §7.1.
  2. `dest_path = workspace_dir / f"direct_stream.{ext}"` (and `direct_media.{ext}`) uses `request.selected_format.ext` directly rather than sanitizing `[a-z0-9]`. Because `direct_stream.` is prepended and `MediaFormat.ext` is `max_length=16`, directory traversal outside `workspace_dir` is blocked on creation (`FileNotFoundError`), but slashes in `ext` cause avoidable task failures.
- **Realistic Impact:** Embedded credentials in raw URLs can trigger unexpected `Authorization: Basic` requests or parser inconsistencies; invalid `ext` characters fail downloads cleanly via `FileNotFoundError` / `OSError`.
- **Safe Validation Steps:** Call `validate_url("https://user:pass@93.184.216.34/")` — currently accepted; call `direct_media.{ext}` with `ext="a/b"` — attempts open inside missing subdir.
- **Recommended Solution:** Reject `parts.username is not None or parts.password is not None` in `validate_url()` (unless intentionally stripped first) and enforce `re.sub(r"[^a-z0-9]", "", ext.lower())[:10] or "bin"` for extensions.
- **Dependencies / Risks:** Minimal; confirm no legitimate platform URL relies on HTTP userinfo.
- **Status:** Confirmed.

---

### SEC-009: Dependency & Supply-Chain Audit — Missing Lockfile & Unpinned Upper Bounds; Vulnerability Scanning Blocked Offline
- **Severity:** Medium (Informational / Hardening)
- **Category:** G. Dependency and supply-chain security
- **File & Line:** [pyproject.toml](file:///c:/Users/kshit/fetchium/pyproject.toml#L11-L39)
- **Relevant Code Evidence:**
  - Only `pyproject.toml` exists with open upper bounds on security-critical packages (`"yt-dlp[default]>=2025.10.22"`, `"gallery-dl>=1.27.0"`), and no pinned `requirements.lock` / `uv.lock` / hash-checked lockfile.
  - Note also optional `PIL` (`Pillow`) is imported at runtime in [ffmpeg_processor.py](file:///c:/Users/kshit/fetchium/core/processing/ffmpeg_processor.py#L524) (`# type: ignore`) but omitted from `pyproject.toml`.
  - In the audit `.venv` (Python `3.15.2`), optional packages `yt-dlp-ejs`, `curl_cffi`, `playwright` are absent (`playwright: False curl_cffi: False yt_dlp_ejs: False`), whereas VPS deployment notes in previous sessions indicate `yt-dlp-ejs` and `curl_cffi` are installed there.
- **Realistic Impact:** Unpinned installs across builds or hosts can pull unvetted upstream releases; without `pip-audit` / CI lockfile checks, CVEs in transitive dependencies (`aiohttp`, `cryptography` if added, `urllib3`, `pillow`, `openpyxl`, `yt-dlp`) go undetected until manual upgrade.
- **Safe Validation Steps:** Checked repo root for lockfiles (none present) and `.venv\Scripts\python.exe -m pip list` (59 packages). Live PyPI advisory queries (`pip-audit`, `pip list --outdated`) could not run inside the network-isolated sandbox (**NOT VERIFIED**).
- **Recommended Solution:** Generate a hashed lockfile (`uv.lock` or `pip-compile --generate-hashes`) for reproducible production deploys, and run `pip-audit` in CI/VPS prior to deployment.
- **Dependencies / Risks:** `yt-dlp` updates frequently for YouTube compatibility; keep a fast Dependabot/CI workflow for lockfile refreshes.
- **Status:** Confirmed (Lockfile gap); **Unverified** (CVE status against live advisory DB due to offline sandbox).
