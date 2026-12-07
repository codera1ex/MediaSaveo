# Media Saveo — Feature Inventory (Code-Verified)

**Audit Date:** 2026-12-02  
**Repository Branch:** `feat/terabox-adapter` (HEAD `cf91c4b`)  
**Verification Rule:** Every entry below reflects behavior verified directly in Python source files, SQLAlchemy models, migrations, and deployment manifests. Discrepancies between documentation (`README.md`, `docs/TELEGRAM_BOT_MASTER_PLAN.md`, `docs/DECISIONS.md`) and live runtime code are explicitly flagged.

---

## 1. User Commands & Entry Interactions

### 1.1 `/start` & Referral Deep-Linking (`/start ref_<telegram_id>`)
- **What it does:** Welcomes users in DMs or groups with a branded banner image (`welcome_banner.jpg`), concise caption, interactive menu buttons, optional welcome sticker, admin start notification, and atomic new-user referral tracking (`+2 Stars` to referrer).
- **How it works internally:**
  1. `parse_referral_referrer_id()` parses `ref_<digits>`.
  2. `_track_welcome_interaction()` calls `ReferralRepository.register_start_and_apply_referral()` (or `UserRepository.upsert_user()`), upserts group telemetry if in a group (`GroupRepository.upsert_group`), and updates Redis daily telemetry (`record_daily_activity()`).
  3. If `outcome.credited` is `True`, `_notify_referrer_credit()` DMs the referrer (non-fatal on `TelegramForbiddenError` / `TelegramBadRequest` / `TelegramRetryAfter`) and appends a two-way confirmation line (`You were referred by <Name> (ID: <id>)`) to the `/start` caption.
  4. If `ADMIN_ALERT_CHAT_ID` (or `ADMIN_USER_IDS[0]`) is configured, sends a user-start notification DM.
  5. Sends optional welcome sticker (`STICKER_WELCOME_ID`), then uploads `bot/assets/welcome_banner.jpg` via `FSInputFile` with custom-emoji fallback (`use_custom_emojis=True` -> `False`) and photo-permission text fallback.
- **Files & Functions:** [start_help.py](file:///c:/Users/kshit/fetchium/bot/handlers/start_help.py) (`handle_start`, `_track_welcome_interaction`, `_notify_referrer_credit`, `_send_welcome_card`, `_dispatch_welcome_response`), [messages.py](file:///c:/Users/kshit/fetchium/bot/ui/messages.py) (`build_start_message`), [common.py](file:///c:/Users/kshit/fetchium/bot/keyboards/common.py) (`build_start_keyboard`), [referral_repo.py](file:///c:/Users/kshit/fetchium/database/repositories/referral_repo.py) (`parse_referral_referrer_id`, `register_start_and_apply_referral`).
- **Dependencies:** `aiogram`, `SQLAlchemy`/`asyncpg`, `redis.asyncio`, `bot/assets/welcome_banner.jpg`.
- **What can fail:**
  - When `FORCE_JOIN_CHANNEL_ID` is set, `ForceJoinMiddleware` intercepts `/start ref_<id>` before `handle_start` executes; clicking `✅ I Joined` later (`fj:verify`) renders a basic welcome message without invoking referral attribution (**BUG-003**).
  - Sending `welcome_banner.jpg` via `FSInputFile` re-uploads disk bytes on every `/start` (**PERF-006**).
  - Synchronous awaits on referrer DM and admin alert run before dispatching the user's welcome card (**PERF-003**).
- **Security risks:** Unthrottled `/start` allows an attacker to spam `admin_alert_chat_id` notifications and trigger repeated DB/Telegram API calls (**SEC-008**).

### 1.2 `/help` & Symmetrical Menu Navigation (`menu:*`)
- **What it does:** Displays usage instructions, service limits (`/start` -> `⚙️ Limits & Speed`), supported platforms (`🌐 Supported Sites`), and bidirectional back navigation across photo captions or text messages.
- **How it works internally:** `handle_help` handles `/help` (allowed through `ForceJoinMiddleware`); `handle_menu_callback` edits `callback.message` caption (when attached to photo) or text across `menu:start`, `menu:help`, `menu:limits`, `menu:platforms` with `TelegramBadRequest` fallback stripping custom emojis.
- **Files & Functions:** [start_help.py](file:///c:/Users/kshit/fetchium/bot/handlers/start_help.py) (`handle_help`, `handle_menu_callback`), [messages.py](file:///c:/Users/kshit/fetchium/bot/ui/messages.py) (`build_help_message`, `build_platforms_message`), [common.py](file:///c:/Users/kshit/fetchium/bot/keyboards/common.py) (`build_help_keyboard`, `build_limits_keyboard`, `build_platforms_keyboard`).
- **Dependencies:** `aiogram`.
- **What can fail:** If custom emojis or styles are unsupported in a chat context, retries once with `use_custom_emojis=False`.
- **Security risks:** Minimal; static templates with HTML-escaped `first_name`.

### 1.3 Group Lifecycle & `@BotUsername` Activation
- **What it does:** Tracks group additions/removals (`my_chat_member`), welcomes groups on addition or `@BotUsername` mentions (when no URL is present), auto-tracks group interactions/downloads, and auto-selects `<=720p` formats in groups without interactive format menus.
- **How it works internally:**
  - `handle_bot_added_to_group` & `handle_bot_removed_from_group` handle `IS_NOT_MEMBER >> IS_MEMBER` and reverse `ChatMemberUpdatedFilter` events via `GroupRepository.upsert_group` / `mark_group_removed`.
  - `GroupBotMentionFilter` checks group messages without `/` commands or URLs for `@bot_username` entities/regex and triggers `handle_group_mention`.
  - `ForceJoinMiddleware` explicitly bypasses `group` / `supergroup` chats.
- **Files & Functions:** [start_help.py](file:///c:/Users/kshit/fetchium/bot/handlers/start_help.py) (`GroupBotMentionFilter`, `handle_group_mention`, `handle_bot_added_to_group`, `handle_bot_removed_from_group`), [group_repo.py](file:///c:/Users/kshit/fetchium/database/repositories/group_repo.py), [force_join.py](file:///c:/Users/kshit/fetchium/bot/middlewares/force_join.py) (`_get_event_chat_type`), [urls.py](file:///c:/Users/kshit/fetchium/bot/handlers/urls.py) (`is_group` auto-format branch).
- **Dependencies:** `aiogram`, `SQLAlchemy`, `redis.asyncio`, `bot_identity.resolve_bot_username`.
- **What can fail:** If group lacks photo send permission, `_send_welcome_card` falls back to text via `_is_photo_permission_error()`.
- **Security risks:** `F.text.contains("://")` in `urls.py` triggers on *any* group message containing `://` (including non-HTTP strings), replying with error cards in group chats.

### 1.4 URL Submission, `/dl <url>`, and `/audio <url>`
- **What it does:** Accepts direct HTTP/HTTPS URLs in message text/captions, `/dl <url>`, or `/audio <url>`, checks maintenance pause and request staleness, and initiates download.
- **How it works internally:**
  - Matches `Command("dl")`, `Command("audio")`, or `F.text.contains("://") | F.caption.contains("://")`.
  - Checks `is_request_stale()` (`STALE_REQUEST_MAX_AGE_SECONDS` and `bot_started_at`), `is_bot_paused(redis_client)`, and `extract_http_url()`.
  - Because `OrchestratorJobService.supports_direct_download = True`, **all** intake routes call `enqueue_direct_download()`, bypassing discovery prompts and enqueueing `ProcessingTask(..., direct_mode=True)` directly onto `queue:process` while launching a background task `_attach_cancel_btn()`.
- **Files & Functions:** [urls.py](file:///c:/Users/kshit/fetchium/bot/handlers/urls.py) (`_process_url_intake`, `_process_url_intake_impl`, `handle_dl_command`, `handle_audio_command`, `handle_url_message`, `extract_http_url`), [orchestrator.py](file:///c:/Users/kshit/fetchium/bot/services/orchestrator.py) (`enqueue_direct_download`).
- **Dependencies:** `aiogram`, `redis.asyncio`, `core/security/ssrf.py`, `core/security/url_normalizer.py`.
- **What can fail:**
  - `supports_direct_download = True` bypasses multi-video/folder/quality selection (`start_discovery`, `queue:discover`, `queue:browser_discover`) in production (**BUG-005**).
  - `_attach_cancel_btn()` runs asynchronously after queueing `ProcessingTask` and can race with worker `ProgressEvent` completion/deletion (**BUG-008**).
  - Sending any `foo://bar` string replies with an invalid-URL error card.
- **Security risks:** Rate limiting and SSRF checks happen inside `OrchestratorJobService`, not before creating `status_msg`? Actually `status_msg = await send_with_flood_guard(...)` is sent at `urls.py:212` **BEFORE** `enqueue_direct()` runs `_check_rate_limit_and_backpressure()` or `validate_url()`! Thus rate-limited users still trigger a bot message + edit on every spam message!

### 1.5 `/status`, `/cancel`, and Inline Callbacks (`cb:*`)
- **What it does:**
  - `/status`: Lists active DB jobs owned by the caller.
  - `/cancel`: Cancels active DB jobs owned by the caller and sets Redis `cancel:<job_id>`.
  - `cb:<token>`: Handles pagination (`page`, `back`), item selection (`item`), format selection (`fmt`), job cancellation (`cancel`), no-op (`noop`), and post-delivery follow-ups (`alt` for `"🎵 Audio (MP3)"` / `"🎬 Best HD"`).
- **How it works internally:**
  - `CallbackStore` (`RedisCallbackStore` in prod) maps random 9-byte `secrets.token_urlsafe(9)` tokens to `CallbackPayload` JSON with TTL (1800s, or 900s for `alt`), enforcing `callback.from_user.id == payload.user_id` and 3s `SET NX` tap locks (`acquire_tap_lock`).
- **Files & Functions:** [status.py](file:///c:/Users/kshit/fetchium/bot/handlers/status.py), [callbacks.py](file:///c:/Users/kshit/fetchium/bot/handlers/callbacks.py), [callback_store.py](file:///c:/Users/kshit/fetchium/bot/services/callback_store.py), [media.py](file:///c:/Users/kshit/fetchium/bot/keyboards/media.py).
- **Dependencies:** `aiogram`, `redis.asyncio`, `pydantic`.
- **What can fail:**
  - In `direct_mode` (active in prod), `OrchestratorJobService.enqueue_direct_download()` does **not** create a `Job` row in PostgreSQL. Therefore `/status`, `/cancel`, `adm /jobs`, and `cancel_job` (`cb:cancel`) querying `JobRepository` **see 0 active jobs** for direct-mode downloads! (**BUG-006** / critical operational gap!).
  - `alt` post-delivery callback creates a new `status_msg` without attaching a `[Cancel]` button, and `HybridDeliveryRouter` drops `reply_markup` on `>50 MB` MTProto uploads.
- **Security risks:** Token entropy (72 bits) + ownership verification prevents IDOR across users. `source_url` inside `alt` payload was already validated before minting and re-validated in `enqueue_direct_download()`.

### 1.6 Inline Mode (`@BotUsername <url>`)
- **What it does:** Intended to serve cached `file_id` videos/audio/photos immediately via Telegram inline queries or return an `"Open Bot to Extract"` deep-link card.
- **How it works internally:** `handle_inline_query` extracts URL, calls `normalize_url()`, queries `media_cache.get()` across 5 signatures, or renders `InlineQueryResultArticle` with `CompatibilityRegistry.match_url()`. `handle_chosen_inline_result` logs selection.
- **Files & Functions:** [inline.py](file:///c:/Users/kshit/fetchium/bot/handlers/inline.py) (`handle_inline_query`, `handle_chosen_inline_result`).
- **Dependencies:** `aiogram`, `TwoTierMediaCache`, `CompatibilityRegistry`, `normalize_url`.
- **What can fail (CODE-VERIFIED GAP):** In `bot/main.py:219`, `media_cache = None` is passed to `create_dispatcher()`, and `bot_username` is **never passed** to `create_dispatcher()`! As a result, `inline.py` NEVER hits `media_cache` and `deep_link` is always `None` (**BUG-002**).
- **Security risks:** `handle_inline_query` validates scheme via `normalize_url()`, does not make outbound network requests, and is gated by `ForceJoinMiddleware` in non-group inline contexts. Note `cache_time=15, is_personal=False` when serving extracted URL metadata.

### 1.7 Force-Join Channel Gate (`FORCE_JOIN_CHANNEL_ID`)
- **What it does:** Requires DM users (excluding admins, groups, `/help`, and `fj:verify`) to join a configured Telegram channel before using the bot, re-checking membership dynamically with a 30s Redis TTL cache (`fj:member:<channel_id>:<user_id>`).
- **How it works internally:** `ForceJoinMiddleware` (registered as outer middleware on messages, callbacks, and inline queries) calls `ForceJoinService.check_membership()` (`bot.get_chat_member`). Non-members receive `build_channel_locked_card` + optional `STICKER_LOCKED_ID`. Tapping `fj:verify` clears cache and re-verifies with `bypass_cache=True`.
- **Files & Functions:** [force_join.py](file:///c:/Users/kshit/fetchium/bot/middlewares/force_join.py), [force_join.py](file:///c:/Users/kshit/fetchium/bot/services/force_join.py), [start_help.py](file:///c:/Users/kshit/fetchium/bot/handlers/start_help.py) (`handle_force_join_verify`).
- **Dependencies:** `aiogram`, `redis.asyncio`.
- **What can fail:** Breaks `/start ref_<id>` referral tracking on first entry (**BUG-003**); if bot lacks permission to call `get_chat_member` in the target channel, `TelegramBadRequest`/`TelegramForbiddenError` silently returns `is_member=False` and locks all non-admin users out (`bot/services/force_join.py:77-78`).
- **Security risks:** Admins bypass Force-Join via `ADMIN_USER_IDS`.

---

## 2. Referral & Telegram Stars Reward Program

### 2.1 Deep-Link Tracking, Uncapped Balances, Two-Way Confirmations, Leaderboard & Claims
- **What it does:** Awards `+2 Stars` per unique new Telegram user joining via `ref_<referrer_id>`, tracks uncapped `star_balance` and `referral_count`, prevents self-referrals/duplicate attributions/existing-user retro-claims, provides `/refer` UI + Top 10 leaderboard + `ref:claim` (`>= 15 Stars` minimum, no maximum), and sends two-way confirmation messages.
- **How it works internally:**
  - DB schema (`users`, `referrals`, `star_transactions`) enforces `ck_users_star_balance_non_negative`, `ck_users_referral_count_non_negative`, `ck_referrals_no_self_referral`, `UNIQUE(referred_user_id)`, and `UNIQUE(idempotency_key)` (`ref:<referred_user_id>`).
  - `ReferralRepository.register_start_and_apply_referral()` acquires `SELECT ... FOR UPDATE` row locks on the referred user and referrer inside a single DB transaction (`session.begin()`) and uses `begin_nested()` savepoint to survive concurrent `IntegrityError`.
  - `/refer`, `menu:refer`, `ref:home`, `ref:top`, and `ref:claim` are handled in `referrals.py` (included into `start_help.router`).
- **Files & Functions:** [referrals.py](file:///c:/Users/kshit/fetchium/bot/handlers/referrals.py), [referral_repo.py](file:///c:/Users/kshit/fetchium/database/repositories/referral_repo.py), [models.py](file:///c:/Users/kshit/fetchium/database/models.py), [20261202_0003_add_referrals_and_stars.py](file:///c:/Users/kshit/fetchium/database/migrations/versions/20261202_0003_add_referrals_and_stars.py), [messages.py](file:///c:/Users/kshit/fetchium/bot/ui/messages.py), [common.py](file:///c:/Users/kshit/fetchium/bot/keyboards/common.py).
- **Dependencies:** PostgreSQL (`SELECT ... FOR UPDATE`, constraints), `aiogram`.
- **What can fail:**
  - `ForceJoinMiddleware` drops `ref_<id>` on blocked first `/start` (**BUG-003**).
  - `tg://user?id=...` fallback URL in `ref:claim` (when admin lacks public username) can trigger `BUTTON_USER_INVALID` (`TelegramBadRequest`), causing silent edit failure while answering `"Eligible to claim!"` (**BUG-013**).
- **Security risks:** Strong transactional anti-abuse controls. Note: `ReferralOutcome` transaction uses `with_for_update()`, which is PostgreSQL-safe (no-op in SQLite tests).

---

## 3. Platform & Media Integrations

### 3.1 `DirectMediaAdapter` (Direct File URLs)
- **What it does:** Extracts and streams direct HTTP/HTTPS `.mp4`, `.m4v`, `.mov`, `.webm`, `.mkv`, `.mp3`, `.m4a`, `.ogg`, `.opus`, `.jpg`, `.jpeg`, `.png`, `.webp` links.
- **How it works internally:** Uses `httpx.AsyncClient` with `follow_redirects=False`, hop-by-hop `validate_redirect_hop()` (`MAX_REDIRECT_HOPS=5`), `verify_pinned_ip()`, `HEAD` pre-check in `discover()`, and chunked `stream("GET")` bounded by `MAX_FILE_SIZE_BYTES`.
- **Files & Functions:** [direct_media_adapter.py](file:///c:/Users/kshit/fetchium/core/providers/direct_media_adapter.py).
- **Dependencies:** `httpx`, `core/security/ssrf.py`.
- **What can fail:** Upstream blocking `HEAD` (returns 403/405), missing `Content-Length` (size enforced during stream instead of discovery).
- **Security risks:** `verify_pinned_ip()` verifies DNS before `httpx`, but `httpx` still resolves DNS independently when opening the socket (DNS rebinding TOCTOU — **SEC-002**).

### 3.2 `YtDlpAdapter` (YouTube & 1,750+ Extractors)
- **What it does:** Primary universal media extractor (`yt-dlp`) supporting video, audio, playlists (in discovery), YouTube JS n-challenge solving, PO Token (`OPERATOR_PO_TOKEN`), optional YouTube proxy (`OPERATOR_YOUTUBE_PROXY_URL`), `curl_cffi` Cloudflare impersonation fallback, `aria2c`/FFmpeg downloader fallback, direct progressive stream shortcut (`_try_download_direct_stream`), and Pinterest/Cloudflare webpage fallback.
- **How it works internally:**
  - Runs `yt_dlp.YoutubeDL` synchronously inside `asyncio.to_thread()` with `asyncio.wait_for` timeouts (`45s` discover, `900s` download), `restrictfilenames=True`, `exec_cmd=None`, and `_YtdlpCallLogger` log scrubbing.
  - Injects `js_runtimes` (`deno`/`node`/`bun`/`qjs`) + `remote_components=["ejs:github"]` when `yt_dlp_ejs` is absent, `cookiefile` from `OPERATOR_COOKIES_PATH`, `extractor_args.youtube.po_token` from `OPERATOR_PO_TOKEN`, and `proxy` **strictly** for YouTube URLs when `OPERATOR_YOUTUBE_PROXY_URL` is configured.
  - On YouTube bot-check / storyboard-only / SABR errors, retries with `player_client=["android_vr", "tv"]` (dropping cookies if rotated cookies detected). On HTTP 403 Cloudflare challenges, retries with `curl_cffi` impersonation if available. On range/connection errors, retries sequentially with native downloader -> `ffmpeg` HLS/HTTP external downloader -> plain `httpx` progressive GET.
- **Files & Functions:** [ytdlp_adapter.py](file:///c:/Users/kshit/fetchium/core/providers/ytdlp_adapter.py), [format_normalizer.py](file:///c:/Users/kshit/fetchium/core/providers/format_normalizer.py), [cookies.py](file:///c:/Users/kshit/fetchium/core/security/cookies.py), [sync_ytdlp_registry.py](file:///c:/Users/kshit/fetchium/scripts/sync_ytdlp_registry.py).
- **Dependencies:** `yt-dlp`, optional `yt-dlp-ejs`, `deno`/`node`, optional `curl-cffi`, optional `aria2c`.
- **What can fail:**
  - Missing `noplaylist: True` in `download()` causes playlist URLs in `direct_mode` to attempt downloading whole playlists (**BUG-007**).
  - `is_transient_range_or_conn_error(TimeoutError())` returns `True`, causing a 900s `TimeoutError` to trigger retries up to ~2,700s (**BUG-009**).
  - Shared mutable `self._last_download_metadata` & `self._last_cookies_status` across concurrent jobs in `processing_worker` (**BUG-010**).
- **Security risks:** `yt-dlp` does not validate HTTP 30x redirect hops or `.m3u8`/`.mpd` segment/key URLs through `core/security/ssrf.py` (**SEC-001**).

### 3.3 `TeraboxProvider` (TeraBox & 19 Official Mirror Domains)
- **What it does:** Discovers single files or folders (recursive `/share/list` up to depth 3) from `terabox.com`, `1024terabox.com`, etc., resolves `dlink` (via `/api/shorturlinfo`, root `/share/list`, POST/GET `/share/download` web/mobile variants, `/share/streaming`), and downloads files up to 2 GB with 1-hour Telegram chat retention.
- **How it works internally:** Dedicated `httpx.AsyncClient` with optional `OPERATOR_TERABOX_PROXY_URL` (HTTP/HTTPS/SOCKS5 via `socksio` or `httpx-socks`) and `OPERATOR_TERABOX_COOKIE` (`ndus`, etc.), hop-by-hop redirect validation, HTML verification page detection, and mtime touch every 30s to protect large downloads from orphan reaping.
- **Files & Functions:** [terabox_provider.py](file:///c:/Users/kshit/fetchium/core/providers/terabox_provider.py), [source_classifier.py](file:///c:/Users/kshit/fetchium/core/providers/source_classifier.py).
- **Dependencies:** `httpx[socks]` / `socksio` / optional `httpx-socks`, `core/security/ssrf.py`.
- **What can fail:**
  - In `direct_mode`, `TeraboxProvider.download()` calls `self.discover()` which resolves `dlink`s for ALL files (up to 25) in a folder even though only item `0` is downloaded (**BUG-012** / **PERF-004**).
  - Step 1 HTML fetch suppresses `SSRFError` via `contextlib.suppress(httpx.HTTPError, SSRFError)` instead of failing fast (**BUG-015**).
  - Datacenter IPs trigger `errno=400141` (`need verify`) without proxy/cookie.
- **Security risks:** `_is_terabox_or_cdn_host()` uses substring matching (`"terabox" in host`, `"dubox" in host`, etc.), allowing cookie leakage if a redirect or URL targets a domain containing those substrings (**SEC-003**). Unpinned `httpx` DNS rebinding TOCTOU (**SEC-002**).

### 3.4 `GalleryDlAdapter` & `webpage_fallback.py` (Instagram, Pinterest, Google `imgres`, Static HTML/OG)
- **What it does:** Extracts single photos, multi-image carousels/albums (capped at 20 images), Instagram `/embed/` posts/reels, Pinterest `pin.it` shortlink expansion (cached in Redis `cache:redirect:*`) and `.mp4` pinimg embeds, Google `/imgres?imgurl=...`, and generic `og:video` / `og:image` tags.
- **How it works internally:** Runs `gallery-dl --dump-json` / `--no-mtime` subprocess via `default_subprocess_runner` with browser UA/Referer and optional Netscape cookies, falling back on failure/empty output to `discover_webpage_fallback()`.
- **Files & Functions:** [gallery_adapter.py](file:///c:/Users/kshit/fetchium/core/providers/gallery_adapter.py), [webpage_fallback.py](file:///c:/Users/kshit/fetchium/core/providers/webpage_fallback.py).
- **Dependencies:** `gallery-dl` CLI binary, `httpx`, `core/security/ssrf.py`.
- **What can fail:** `gallery-dl` binary missing from `PATH` outside `.venv` if `systemd` doesn't invoke via `.venv` or subprocess PATH lacks it; `gallery-dl` download returns only `files[0]` directly while `FFmpegProcessor._passthrough_image_or_album()` gathers `extra_paths` from `workspace.path.rglob("*")`.
- **Security risks:** `gallery-dl` CLI follows HTTP redirects and image CDN links internally without `ssrf.py` validation (**SEC-001**).

### 3.5 `BrowserDiscoveryAdapter` (`workers/browser_worker.py`)
- **What it does:** Launches headless Chromium via Playwright to discover dynamically injected `<video>`, `<source>`, `og:video`, `.m3u8`/`.mpd`/`.mp4` network responses on JS-heavy webpages while intercepting subrequests via `handle_ssrf_route()` and detecting EME/Widevine/PlayReady/FairPlay DRM or login walls.
- **How it works internally:** Consumes `DiscoveryTask` from `queue:browser_discover`, creates a new Chromium instance per job, attaches `page.route("**/*", handle_ssrf_route)` (aborting images/fonts/stylesheets and SSRF-blocked URLs), waits for `domcontentloaded` + `networkidle`, and saves `MediaItem` rows.
- **Files & Functions:** [browser_adapter.py](file:///c:/Users/kshit/fetchium/core/providers/browser_adapter.py), [browser_ssrf.py](file:///c:/Users/kshit/fetchium/core/providers/browser_ssrf.py), [browser_worker.py](file:///c:/Users/kshit/fetchium/workers/browser_worker.py).
- **Dependencies:** `playwright` + Chromium (optional extra `[browser]`, not installed in bot `.venv`, isolated in `Dockerfile.browser` / `worker-browser`).
- **What can fail (CODE-VERIFIED GAP):** **Never enqueued anywhere in `bot/` or `workers/discovery_worker.py`** (`enqueue_browser_discovery` is never called outside worker shutdown re-queueing)! Therefore JS-rendered dynamic discovery is currently unreachable by users (**BUG-005**).
- **Security risks:** `handle_ssrf_route` calls `route.continue_()` after `validate_url()`, leaving a DNS-rebinding TOCTOU gap (`Chromium` resolves DNS independently) (**SEC-002**); `Dockerfile.browser` relies on container isolation rather than egress firewalling.

### 3.6 Compatibility Registry (`1,750` yt-dlp + `7` Tier-1 + `2` Generic Entries)
- **What it does:** Indexes 1,759 provider entries in memory for inline query provider labels (`inline.py`) and `/provider_status` count.
- **How it works internally:** `CompatibilityRegistry.load_from_manifests()` reads `tier1_platforms.json` (7), `ytdlp_extractors.json` (1,750), and `generic_rules.json` (2).
- **Files & Functions:** [compatibility_registry.py](file:///c:/Users/kshit/fetchium/core/providers/compatibility_registry.py), `core/providers/manifests/*.json`, [sync_ytdlp_registry.py](file:///c:/Users/kshit/fetchium/scripts/sync_ytdlp_registry.py).
- **What can fail / Discrepancy:** Never synced to PostgreSQL `provider_registry` table at startup, and disabled status is never enforced in `ProviderRegistry` or `YtDlpAdapter` (**BUG-004**).

---

## 4. Media Processing, Delivery & Cache

### 4.1 `FFmpegProcessor` (Video Remux/Transcode, Audio Toolkit, Images, Documents)
- **What it does:** Probes input via `ffprobe`, fast-remuxes compatible H.264 + AAC/MP3 streams (`-c copy -movflags +faststart`), falls back to H.264 copy + AAC audio or `libx264 ultrafast crf 25` transcode, extracts MP3 (`libmp3lame -q:a 2 -id3v2_version 3`), M4A (`aac 192k`), or Telegram Voice (`libopus 48k`), trims clips if `ClipRange` provided, validates image magic bytes & converts WebP/AVIF/oversized images (`>10MB` or `w+h>10000` or ratio `>20`) to JPEG via PIL/FFmpeg, and passes through documents/albums safely.
- **Files & Functions:** [ffmpeg_processor.py](file:///c:/Users/kshit/fetchium/core/processing/ffmpeg_processor.py), [workspace.py](file:///c:/Users/kshit/fetchium/core/processing/workspace.py).
- **Dependencies:** `ffmpeg`, `ffprobe`, optional `Pillow` (`PIL` — **not listed in `pyproject.toml`**; gracefully falls back to `ffmpeg`).
- **What can fail / Discrepancy:** `ClipRange` parsing (`01:15-02:30` from chat message, `SMART-08`) is implemented in `MediaContracts`/`FFmpegProcessor` but **never parsed or populated** in `bot/handlers/urls.py`, `OrchestratorJobService`, or `workers/processing_worker.py`! Subtitle extraction (`OutputKind.SUBTITLES`) is also unimplemented in `build_ffmpeg_command()` (only `ext_map` entry exists; `else` branch treats it as audio!).

### 4.2 Hybrid Delivery (`Bot API <= 50 MB` & `MTProto 50 MB – 2 GB`) & Post-Delivery Actions
- **What it does:** Routes `<= 51,380,224 B` (~49 MB) uploads via `aiogram` Bot API (`send_video`, `send_audio`, `send_voice`, `send_photo` with `>10MB`/dimension `send_document` fallback, `send_media_group` in chunks of 10), and `49 MB – 2 GB` (`MAX_FILE_SIZE_BYTES = 2,097,152,000`) via `Telethon` Bot-Token MTProto (`ADR-001`).
- **Files & Functions:** [router.py](file:///c:/Users/kshit/fetchium/core/delivery/router.py), [delivery_transport.py](file:///c:/Users/kshit/fetchium/bot/services/delivery_transport.py), [mtproto_client.py](file:///c:/Users/kshit/fetchium/core/delivery/mtproto_client.py).
- **Dependencies:** `aiogram`, `Telethon`, `TELEGRAM_API_ID`, `TELEGRAM_API_HASH`, `BOT_TOKEN`.
- **What can fail:**
  - `AiogramDeliveryTransport._last_message_ids` & `BotTokenMTProtoUploader._last_message_ids` race across concurrent worker tasks (**BUG-011**).
  - `BotTokenMTProtoUploader.start()` lacks a lock -> SQLite session lock crash if two large uploads initialize concurrently (**BUG-011**).
  - MTProto returns `(None, doc_id)` — **no Bot-API `file_id` is captured or cached** for `>50 MB` uploads, and `reply_markup` (`Audio MP3`/`Best HD`) is dropped on MTProto deliveries (**BUG-016**).

### 4.3 2-Tier `file_id` Cache & Safety Auto-Delete
- **What it does:** Caches non-volatile platforms in L1 Redis (`cache:fileid:*`, 7d TTL) + L2 PostgreSQL (`media_cache`), bypassing YouTube/Instagram/Pinterest (`_CACHE_BYPASS_DOMAINS`), and self-heals on `StaleFileIdError`. Schedules message auto-deletion for non-core links (`60s`) and TeraBox (`3600s` = `1 hour`).
- **Files & Functions:** [media_cache.py](file:///c:/Users/kshit/fetchium/core/cache/media_cache.py), [cache_repo.py](file:///c:/Users/kshit/fetchium/database/repositories/cache_repo.py), [auto_delete.py](file:///c:/Users/kshit/fetchium/core/delivery/auto_delete.py), [cleanup_worker.py](file:///c:/Users/kshit/fetchium/workers/cleanup_worker.py).
- **What can fail:** **`cleanup_worker.py` unconditionally wipes the entire `media_cache` table (`purge_all`) and all Redis `cache:*` keys every 15 minutes** (**BUG-001**)! Also `pop_due_autodeletes()` removes Redis entries before `bot.delete_message()` succeeds, risking lost deletions on transient Telegram errors (**BUG-012b**).

---

## 5. Admin & Owner Control Center (`bot/handlers/admin.py`)
- **What it does:** Strictly restricted to `ADMIN_USER_IDS` via `AdminOnlyFilter` + per-handler checks, writing `admin_audit_logs` on sensitive actions:
  - `/admin`, `/stats`, `adm:stats`: Live Control Center (status, uptime, Bot/Redis ping, Users/DAU, Groups/Active/Downloads, 24h Jobs/Cache/Active/Registry, download speed, disk/tmpfs usage, redacted YT/TeraBox proxy health, recent failed error codes).
  - `adm:health`: Detailed system/network/cookie/PO-token diagnostics (credentials redacted).
  - `adm:groups` & `adm:groups_export`: Shows **Top 4 Active Groups** + exports all active/inactive groups as a formula-injection-sanitized `.xlsx` Excel file via `openpyxl` in an immediately deleted `TemporaryDirectory`.
  - `/pause`, `/resume`, `adm:pause`, `adm:resume`: Global maintenance toggle (`bot:paused` in Redis).
  - `/broadcast <text>` + `adm:bc_ok:<tok>` / `adm:bc_no:<tok>`: Two-step confirmed announcement to all non-banned users (`20 msg/s` throttled with `RetryAfter` handling).
  - `/jobs`, `/limits`, `/provider_status`, `/disable_provider`, `/enable_provider`, `/cookies_status`.
  - `/referrals` & `/deductstars <user_id> <amount> [note]`: Referral ledger overview, atomic idempotent Star payout deduction, and user payout notification DM.
- **Files & Functions:** [admin.py](file:///c:/Users/kshit/fetchium/bot/handlers/admin.py), [auth_admin.py](file:///c:/Users/kshit/fetchium/bot/middlewares/auth_admin.py), [system_telemetry.py](file:///c:/Users/kshit/fetchium/bot/services/system_telemetry.py), [groups_export.py](file:///c:/Users/kshit/fetchium/bot/services/groups_export.py), [admin_repo.py](file:///c:/Users/kshit/fetchium/database/repositories/admin_repo.py).
- **What can fail / Risks:**
  - `/disable_provider` & `/enable_provider` do not affect actual workers/extraction (**BUG-004**).
  - `/jobs` misses `direct_mode` jobs (no Postgres rows created).
  - `execute_throttled_broadcast` runs inline inside the `adm:bc_ok` callback handler (blocks webhook/update loop on large user bases — **BUG-014**).
  - If `BOT_MODE=webhook` is used with empty `WEBHOOK_SECRET`, unauthenticated external callers can spoof admin updates (**SEC-004**).
