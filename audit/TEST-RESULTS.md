# Media Saveo — Safe Local Test & Static Scan Results

**Audit Date:** 2026-12-02  
**Branch:** `feat/terabox-adapter` (HEAD `cf91c4b`)  
**Safety Compliance:** Only local, isolated, non-destructive checks were executed. No real external downloads, live Telegram Bot API/MTProto calls, production DB/Redis connections, or deployments were run.

---

## 1. Executed Checks & Observed Results

| Check | Command | Outcome | Observed Details |
|---|---|---|---|
| **Test Suite (Unit + Integration + Security)** | `.venv\Scripts\python.exe -m pytest -v` | **PASS** (exit `0`) | **238 passed** in **23.81s** (`tests/unit`, `tests/integration`, `tests/security` using mocks / SQLite / in-memory Redis) |
| **Linting** | `.venv\Scripts\python.exe -m ruff check .` | **PASS** (exit `0`) | `All checks passed!` |
| **Formatting** | `.venv\Scripts\python.exe -m ruff format --check .` | **PASS** (exit `0`) | `140 files already formatted` |
| **Static Typecheck (App Packages)** | `.venv\Scripts\python.exe -m mypy bot core workers database` | **PASS** (exit `0`) | `Success: no issues found in 93 source files` |
| **Static Typecheck (Full `Makefile` Gate incl. `tests`)** | `.venv\Scripts\python.exe -m mypy bot core workers database tests` | **FAIL** (exit `1`) | **48 errors in 9 test files** (`134` checked): `test_db_connect_retry.py`, `test_instagram_and_gallery_cookies.py`, `test_referral_system.py`, `test_zero_retention_purge.py`, `test_vps_deploy_and_tracing.py`, `test_terabox_retention_and_admin_telemetry.py`, `test_stale_and_supersede.py`, `test_terabox_provider.py`, `test_scale_100k_hardening.py` |
| **Bandit-Style Security Rules (`ruff --select S`)** | `.venv\Scripts\python.exe -m ruff check --select S bot core workers database` | **Findings Reported** (exit `1`) | **14 rule hits** (`S101` `assert` statements in 6 places, `S104` `0.0.0.0` webhook host binding in `core/config.py:42`, `S108` `/dev/shm` temp path warnings, `S110`/`S112` silent exception suppression in `auto_delete.py` & `ffmpeg_processor.py`) |
| **Secret Tracking & History Check** | `git ls-files` + `git log --all` + `git grep` | **PASS** (exit `0`) | Zero `.env`, `cookies.txt`, or `*.session` files committed in repo or git history; zero hardcoded API tokens in `bot/`, `core/`, `workers/`, `database/` |
| **Migration Chain Verification** | `.venv\Scripts\python.exe -m alembic history` | **PASS** (exit `0`) | Linear chain verified: `<base> -> 20261130_0001 -> 20261202_0002 -> 20261202_0003 (head)` |
| **Config Validation (`.env.example`)** | `Settings(_env_file='.env.example')` | **PASS** (exit `0`) | Loaded cleanly: `bot_mode=polling`, `max_file_size_bytes=2097152000`, `bot_api_max_bytes=51380224` |
| **Manifest Integrity** | `json.load(ytdlp_extractors.json)` | **PASS** (exit `0`) | `1,750` yt-dlp extractor entries + `7` tier1 + `2` generic rules |
| **Host/Venv Runtime Tools Probe** | `Get-Command` / `importlib` / `pip list` | **INFO** | Local `.venv`: 59 packages (`aiogram 3.34.0`, `yt-dlp 2026.11.23`, `gallery-dl 1.32.21`, `Telethon 1.46.0`, `openpyxl 3.1.5`, `socksio 1.0.0`). Optional packages **absent in local `.venv`**: `playwright`, `curl_cffi`, `yt_dlp_ejs`; local host binaries: `ffmpeg`/`ffprobe`/`node` present, `deno`/`aria2c` absent on PATH |

---

## 2. Checks Marked `NOT VERIFIED` (and Why)

1. **CVE / Outdated Package Vulnerability Audit (`pip-audit`, `pip list --outdated`):** **NOT VERIFIED** — `pip-audit` and `safety` are not installed in `.venv`, and the audit sandbox blocks outbound network access to PyPI / OSV (`NameResolutionError: Failed to resolve 'pypi.org'`).
2. **Dedicated SAST / Secret Scanners (`bandit`, `gitleaks`, `trufflehog`):** **NOT VERIFIED** — Not installed in local `.venv` or host environment (supplemented via `ruff --select S` and `git grep` / `git log` inspection).
3. **PostgreSQL 16 + Redis 7 Live Integration (`alembic upgrade head`, `SELECT ... FOR UPDATE`, `JSONB`, Lua/Redis TTL & Pub/Sub):** **NOT VERIFIED** — Existing integration tests mock Redis/DB or use SQLite; live Postgres (`asyncpg`) + Redis server checks were not run against production or local containers.
4. **Live External Extractions & Delivery (YouTube, TeraBox, Instagram, Pinterest, Chromium Playwright, Bot API / Telethon MTProto 2 GB Upload):** **NOT VERIFIED** — Excluded intentionally per safety rules (no external downloads, no production credentials, no live Telegram traffic).
5. **Docker Compose Build (`Dockerfile.bot`, `Dockerfile.browser`) & Linux `systemd` Runtime (`20.203.98.121`):** **NOT VERIFIED** — Local workstation is Windows (`win32`), and deployment/VPS inspection is out of scope for this read-only code audit.
