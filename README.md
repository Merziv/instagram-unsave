# Instagram Saved-Posts Unsave App

Local-only fullstack web application (FastAPI + React/TypeScript/Vite) that reuses your currently logged-in Firefox Instagram session (`gallery-dl`-style lock-safe SQLite+WAL cookie extraction) to scan all posts and reels of a target Instagram profile, immediately unsave every saved item found, optionally run a post-run read-only verification scan, and display a grouped green/red status report.

## Security & Privacy Guarantees

- **Localhost only:** The standalone desktop launcher binds to `127.0.0.1` on a free ephemeral port; development mode binds to `127.0.0.1:8000` with CORS restricted to `http://127.0.0.1:5173` and `http://localhost:5173`.
- **Zero cookie persistence:** Cookies (`sessionid`, `csrftoken`, `ds_user_id`) are read from a temporary snapshot of Firefox's `cookies.sqlite` (+ `-wal`/`-shm` when Firefox is running), held strictly in memory for the duration of a request/run, masked in object representations, and never written to SQLite, logs, or API responses.

## Windows Standalone App (`InstagramUnsave.exe`)

If you just want to run the app on Windows without installing Python or Node.js:

1. Download `InstagramUnsave.exe` (and optionally `SHA256SUMS.txt` to verify its SHA-256 checksum) from the latest [GitHub Release](https://github.com/Merziv/instagram-unsave/releases/latest).
2. Make sure you are signed into Instagram in **Firefox**.
3. Double-click `InstagramUnsave.exe`:
   - Starts the bundled FastAPI server on `127.0.0.1` using an ephemeral port.
   - Opens a dedicated desktop app window (Microsoft Edge, Google Chrome, or Brave in `--app` mode, falling back to your default browser).
   - Stores run history and resumable checkpoints in `%LOCALAPPDATA%\InstagramUnsave\runs.db` (outside the executable folder, so updates preserve history).
   - Automatically stops the background server when you close the app window.

You can also run a headless self-test of the packaged binary at any time:

```powershell
.\InstagramUnsave.exe --smoke-check
```

## In-App GitHub Auto-Updates

- On startup (and whenever you click **Sprawdź aktualizacje** in the header), the app checks the latest stable GitHub Release (`Merziv/instagram-unsave`) over HTTPS.
- When a newer version is available inside the packaged Windows `.exe`, clicking **Pobierz i zaktualizuj**:
  1. Downloads `SHA256SUMS.txt` and `InstagramUnsave.exe` strictly over HTTPS from official GitHub hosts.
  2. Verifies the downloaded binary's SHA-256 hash before staging (mismatched files are deleted immediately).
  3. Performs a rollback-safe atomic executable replacement and relaunches the updated `InstagramUnsave.exe`.
- In source/development mode, the banner still shows newer versions and links directly to the GitHub Release page.
- Optional environment overrides: `IG_UNSAVE_GITHUB_REPO` (`owner/repo`) and `IG_UNSAVE_GITHUB_TOKEN` (for higher GitHub API rate limits).

## Building the Windows `.exe` Locally

Install the `dev` and `build` extras (includes `pyinstaller>=6.15`) alongside frontend dependencies, then run the release build script:

```powershell
uv venv
uv pip install -e ".[dev,build]"
npm --prefix frontend install
.\scripts\build_release.ps1
```

`.\scripts\build_release.ps1` runs the full verification pipeline end-to-end:

1. Backend test suite (`.venv\Scripts\pytest.exe -v`, including version-sync checks)
2. Frontend test suite (`npm --prefix frontend test`)
3. Frontend production build (`npm --prefix frontend run build`)
4. PyInstaller single-file build (`InstagramUnsave.spec`, `--onefile --noconsole`, `upx=False`)
5. Real frozen smoke check (`dist\InstagramUnsave.exe --smoke-check`, verifying exit code `0`)
6. `dist\SHA256SUMS.txt` generation (UTF-8 without BOM) and verification against `backend.app.updater.parse_sha256sums`

The build outputs `dist\InstagramUnsave.exe` and `dist\SHA256SUMS.txt`.

## Cutting a GitHub Release

1. Update the version to the exact same `X.Y.Z` value in all three files (enforced by `backend/tests/test_version_sync.py`):
   - `pyproject.toml` (`[project].version`)
   - `backend/app/version.py` (`APP_VERSION`)
   - `frontend/package.json` (`version`)
2. Run `.\scripts\build_release.ps1` locally to confirm all tests pass and the frozen `.exe` passes `--smoke-check`.
3. Commit the version bump, then tag and push to publish a GitHub Release:

```bash
git tag vX.Y.Z && git push origin vX.Y.Z
```

*(In Windows PowerShell 5.1, run `git tag vX.Y.Z; if ($LASTEXITCODE -eq 0) { git push origin vX.Y.Z }`.)*

## Prerequisites (Development & Local Builds)

- **Python 3.11+** (tested on Python 3.14)
- **Node.js 24+** (`npm`)
- **Firefox** with an active Instagram login (`instagram.com`)

## Setup

### Windows (PowerShell 5.1)

```powershell
uv venv
uv pip install -e ".[dev]"
npm --prefix frontend install
```

*(Alternatively, without `uv`: `python -m venv .venv; .venv\Scripts\pip install -e ".[dev]"`.)*

### macOS / Linux

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
npm --prefix frontend install
```

## Running the App

### Option 1: Single-Port Local Mode (recommended)

Build the frontend bundle into `frontend/dist/` and let FastAPI serve both the API and the UI on `http://127.0.0.1:8000`:

```powershell
# Windows PowerShell
npm --prefix frontend run build
.venv\Scripts\uvicorn backend.app.main:app --host 127.0.0.1 --port 8000
```

```bash
# macOS / Linux
npm --prefix frontend run build
.venv/bin/uvicorn backend.app.main:app --host 127.0.0.1 --port 8000
```

Open `http://127.0.0.1:8000` in your browser.

### Option 2: Development Mode (Hot Reload)

Run backend and frontend in two separate terminals:

```powershell
# Terminal 1 — FastAPI backend (127.0.0.1:8000)
.venv\Scripts\uvicorn backend.app.main:app --host 127.0.0.1 --port 8000 --reload

# Terminal 2 — Vite dev server (127.0.0.1:5173, proxies /api -> 127.0.0.1:8000)
npm --prefix frontend run dev
```

Open `http://127.0.0.1:5173` in your browser.

## Firefox Profiles & Multi-Account Containers

- Firefox profiles are auto-detected from `profiles.ini` (and `installs.ini`) on Windows (`%APPDATA%\Mozilla\Firefox`), macOS (`~/Library/Application Support/Firefox`), and Linux (`~/.mozilla/firefox` with snap/flatpak fallback).
- If you use **Firefox Multi-Account Containers**, select the container name from the **Kontener** dropdown in the UI. Leave it on **Brak (domyślny kontener)** for normal (non-container) tabs.
- You do **not** need to close Firefox: the backend copies `cookies.sqlite`, `cookies.sqlite-wal`, and `cookies.sqlite-shm` into a temporary directory, reads the latest cookies, and deletes the temporary copy immediately.

## Safety Limits & Large Profiles (>1,000 Posts)

To protect your Instagram account when scanning large profiles:

| Preset | Read delay | Write delay | Periodic cooldowns | Hourly caps |
| --- | --- | --- | --- | --- |
| **Bezpieczny (`conservative`, default)** | 2.5–5.5 s | 3.5–7.0 s | 25–45 s / 15 pages, 15–30 s / 10 writes | 120 req/h, 40 writes/h |
| **Zrównoważony (`balanced`)** | 1.5–3.2 s | 2.5–5.0 s | 15–25 s / 25 pages, 10–20 s / 15 writes | 180 req/h, 60 writes/h |

- **Circuit-breaker aborts:** Any `checkpoint_required`, `challenge_required`, `login_required`, `sentry_block`, `feedback_required`, HTML login wall, or missing `has_viewer_saved` schema drift immediately halts the run without unsafe retries and displays the exact **Powód przerwania**.
- **Resumable checkpoints:** Pagination cursors and seen media PKs are stored in local SQLite (`data/runs.db`) so interrupted runs can be resumed from their last checkpoint via **Wznów od punktu zatrzymania**.
- **Single active run:** Only one scan can run at a time; concurrent start attempts return HTTP `409 Conflict`.
- **Read-only post-run verification:** Enabled by default, re-scans posts and reels without issuing any write requests to confirm exact before/after counts and detect silent unsave failures.

## Running Tests

```powershell
# Backend tests (Windows PowerShell)
.venv\Scripts\pytest -v

# Frontend tests & production build
npm --prefix frontend test
npm --prefix frontend run build
```
