# Instagram Unsave

Local-only Windows desktop and fullstack application (FastAPI + React/TypeScript/Vite, packaged into a single-file `InstagramUnsave.exe`) that reuses your active Firefox Instagram session (`gallery-dl`-style lock-safe SQLite+WAL cookie extraction) to scan all posts and reels of a target Instagram profile, unsave every saved item found or only the ones you pick from a photo grid, optionally verify the result with a read-only pass, and display a grouped green/red status report.

## Security & Privacy Guarantees

- **Localhost only + CSRF protection:** The desktop launcher binds to `127.0.0.1` on a free ephemeral port; development mode binds to `127.0.0.1:8000` with CORS restricted to `http://127.0.0.1:5173` and `http://localhost:5173`. Local `/api/*` requests reject non-loopback `Host` headers, and `POST /api/*` requests reject cross-site (`Sec-Fetch-Site: cross-site`) and foreign `Origin` headers.
- **Zero cookie persistence:** Cookies (`sessionid`, `csrftoken`, `ds_user_id`) are read from a temporary snapshot of Firefox's `cookies.sqlite` (+ `-wal`/`-shm` while Firefox stays open), held strictly in memory for the duration of a request/run, masked in object representations, and never written to SQLite, logs, or API responses. The one exception is the numeric account ID (the value of `ds_user_id`, not a secret): it is kept in local SQLite so that runs and the saved index stay tied to their account, and is returned by the local API.
- **Photo and video previews:** Links to post photos and videos are kept with the run history in local SQLite. The app window loads the photos, and a video when you play it, straight from Instagram's image servers (`*.fbcdn.net`, `*.cdninstagram.com`) without cookies. The app writes photo and video files only when you download them. The browser cache of its window is in a temporary profile that is deleted on exit. If the app opens in your default browser, photos may stay in that browser's cache.

## Windows Standalone App (`InstagramUnsave.exe`)

To run the app on Windows without installing Python or Node.js:

1. Download `InstagramUnsave.exe` (and optionally `SHA256SUMS.txt` to verify its SHA-256 checksum) from [GitHub Releases](https://github.com/Merziv/instagram-unsave/releases) once a release is published, or build it locally with `.\scripts\build_release.ps1`.
2. Make sure you are signed into Instagram in **Firefox**.
3. Double-click `InstagramUnsave.exe`:
   - Starts the bundled FastAPI server on `127.0.0.1` using an ephemeral port.
   - Opens a centered `1400×920` dark desktop window (DPI-normalized to the screen work area, with the bundled app icon) using Microsoft Edge, Google Chrome, or Brave in `--app` mode, falling back to your default browser.
   - Automatically verifies your default Firefox Instagram session at startup, displays live session status and your total saved-posts count in the top bar, and gradually builds an automatic local **Top autorzy w zapisanych** index in SQLite.
   - Stores run history and resumable checkpoints in `%LOCALAPPDATA%\InstagramUnsave\runs.db` (outside the executable folder, so updates preserve history; runs interrupted by a crash or forced close are automatically recovered as resumable on next launch).
   - Automatically stops the background server when you close the app window. If the app opened as a tab in your default browser, this can take about a minute after you close the tab.

Run a headless self-test of the packaged binary at any time:

```powershell
.\InstagramUnsave.exe --smoke-check
```

## In-App GitHub Auto-Updates

- On startup, the app silently checks the latest stable GitHub Release (`Merziv/instagram-unsave`) over HTTPS — network errors or missing releases stay quiet until you click **Sprawdź aktualizacje** in the top bar.
- When a newer version is available inside the packaged Windows `.exe`, clicking **Pobierz i zaktualizuj**:
  1. Downloads `SHA256SUMS.txt` and `InstagramUnsave.exe` strictly over HTTPS from official GitHub hosts (up to 5 verified redirects, stripping auth tokens on CDN hosts).
  2. Verifies the downloaded binary's SHA-256 hash before staging (mismatched files are deleted immediately).
  3. Performs a rollback-safe atomic executable replacement and relaunches the updated `InstagramUnsave.exe` (errors are logged to `%LOCALAPPDATA%\InstagramUnsave\updates\apply_update.log`, and failed swaps restore and relaunch the previous executable).
- In source/development mode, the update banner still reports newer versions and links directly to the GitHub Release page.

### Environment Overrides

- `IG_UNSAVE_DB_PATH` — custom path for the SQLite history/checkpoint database (defaults to `%LOCALAPPDATA%\InstagramUnsave\runs.db` when frozen, `data/runs.db` in source mode).
- `IG_UNSAVE_FRONTEND_DIST` — custom path for the built frontend bundle directory.
- `IG_UNSAVE_GITHUB_REPO` — override the `owner/repo` slug used by the update checker.
- `IG_UNSAVE_GITHUB_TOKEN` — optional GitHub token for higher GitHub API rate limits.

## Building the Windows `.exe` Locally

Install the `dev` and `build` extras (includes `pyinstaller>=6.15`) alongside frontend dependencies, then run the release build script. `constraints.txt` holds the exact versions CI and releases use; its first lines show the command that rebuilds it (add `--upgrade` for newer versions):

```powershell
uv venv
uv pip install -e ".[dev,build]" -c constraints.txt
npm --prefix frontend ci
.\scripts\build_release.ps1
```

*(Application icons in `assets/icon.ico` and `frontend/public/` are committed in the repository and can be regenerated with `.venv\Scripts\python.exe scripts\generate_icon.py`.)*

`.\scripts\build_release.ps1` runs the full verification pipeline end-to-end:

1. Backend test suite (`.venv\Scripts\pytest.exe -v`, including version-sync checks)
2. Frontend test suite (`npm --prefix frontend test`)
3. Frontend production build (`npm --prefix frontend run build`)
4. PyInstaller single-file build (`InstagramUnsave.spec`, `--onefile --noconsole`, `upx=False`, embedded `assets/icon.ico`)
5. Real frozen smoke check (`dist\InstagramUnsave.exe --smoke-check`, verifying exit code `0`)
6. `dist\SHA256SUMS.txt` generation (UTF-8 without BOM) and verification against `backend.app.updater.parse_sha256sums`

The build outputs `dist\InstagramUnsave.exe` and `dist\SHA256SUMS.txt`.

## Cutting a GitHub Release

1. Update the version to the exact same `X.Y.Z` value in all three files (enforced by `backend/tests/test_version_sync.py`):
   - `pyproject.toml` (`[project].version`)
   - `backend/app/version.py` (`APP_VERSION`)
   - `frontend/package.json` (`version`)
2. Run `.\scripts\build_release.ps1` locally to confirm all tests pass and the frozen `.exe` passes `--smoke-check`.
3. Commit the version bump, then tag and push. The release workflow runs the same `scripts\build_release.ps1` and publishes both files with `gh release create`; it stops if a release with that tag already exists:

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
uv pip install -e ".[dev]" -c constraints.txt
npm --prefix frontend install
```

*(Alternatively, without `uv`: `python -m venv .venv; .venv\Scripts\pip install -e ".[dev]" -c constraints.txt`.)*

### macOS / Linux

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]" -c constraints.txt
npm --prefix frontend install
```

## Running from Source

### Option 1: Desktop Window Mode (Windows)

Build the frontend bundle into `frontend/dist/` and launch the centered desktop window directly via `desktop_launcher.py`:

```powershell
npm --prefix frontend run build
.venv\Scripts\python.exe desktop_launcher.py
```

### Option 2: Single-Port Local Mode

Serve both the API and built UI on `http://127.0.0.1:8000`:

```powershell
# Windows PowerShell
npm --prefix frontend run build
.venv\Scripts\uvicorn backend.app.main:create_app --factory --host 127.0.0.1 --port 8000
```

```bash
# macOS / Linux
npm --prefix frontend run build
.venv/bin/uvicorn backend.app.main:create_app --factory --host 127.0.0.1 --port 8000
```

Open `http://127.0.0.1:8000` in your browser.

### Option 3: Development Mode (Hot Reload)

Run backend and frontend in two separate terminals:

```powershell
# Terminal 1 — FastAPI backend (127.0.0.1:8000)
.venv\Scripts\uvicorn backend.app.main:create_app --factory --host 127.0.0.1 --port 8000 --reload

# Terminal 2 — Vite dev server (127.0.0.1:5173, proxies /api -> 127.0.0.1:8000)
npm --prefix frontend run dev
```

Open `http://127.0.0.1:5173` in your browser.

## Firefox Profiles & Multi-Account Containers

- Firefox profiles are auto-detected from `profiles.ini` (and `installs.ini`) on Windows (`%APPDATA%\Mozilla\Firefox`), macOS (`~/Library/Application Support/Firefox`), and Linux (`~/.mozilla/firefox` with snap/flatpak fallback).
- On launch, the default profile is selected and verified automatically; click **Sprawdź sesję** to re-check after switching profile/container or logging in.
- If you use **Firefox Multi-Account Containers**, pick the container from the **Kontener** dropdown. Leave it on **Domyślny** for normal (non-container) tabs.
- You do **not** need to close Firefox: the backend copies `cookies.sqlite`, `cookies.sqlite-wal`, and `cookies.sqlite-shm` into a temporary directory, reads the latest cookies, and deletes the temporary copy immediately.

## Picking What to Unsave

**Skanuj i wybierz** scans the profile without unsaving anything, then shows a photo grid of the saved posts and reels.

- Click a tile to pick it, or Shift+click to pick a range. **Posty** and **Rolki** narrow the grid.
- The bottom bar shows how long unsaving will take within the hourly caps, including the check. Unsaving starts after you confirm with **Tak, usuń**.
- With **Weryfikuj wynik (read-only)** on, only the picked items are checked, one request each. The profile is not read again.
- The scan stays in the history, so you can pick after a restart or pick more later. Tiles picked but not yet confirmed are forgotten when the app closes.
- Only the account that made a scan can unsave from it. When another account is signed in, the report and the gallery name the right one, and the buttons for unsaving, resuming, verifying and refreshing links are off. The gallery and downloads still work.
- **Powiększ** shows one photo at a time in the largest size Instagram gave during the scan, usually about 1080 px wide. Click the photo for full resolution, use the arrow keys to move on, and press Space to pick. Click the cover of a reel to play it in the app. While it plays, Space pauses it. **Pobierz to zdjęcie** or **Pobierz ten film** saves only the shown photo or video.
- **Pobierz zaznaczone** saves all photos and videos of the picked posts to a subfolder `@account` of the folder shown at the top, by default `Instagram Unsave` in your Downloads. **Zmień** picks another folder, and the app remembers it. The files come straight from Instagram's image servers without cookies, so this adds no requests from your account. Files that are already there are skipped. **Otwórz folder** then shows the folder in Explorer. A photo or video downloaded in the large view opens with **Otwórz plik** in the program Windows uses for its type. When the scan has no video link, the cover is saved as `_okladka` and the post counts as incomplete. Scans made by an older version have only one small photo per post, saved as `_podglad`.
- **Otwórz** and the post links in the report open a tab in the selected Firefox profile, where you are signed in. The tab opens outside containers, unless Firefox itself is set to open instagram.com in one.
- Photo and video links expire after about 4 days. The tile then shows **Brak zdjęcia**. **Odśwież** on the tile, or **Odśwież link** in the large view, reads new links for that one post. It takes about 10 seconds and two requests from the account that made the scan, counted in its hourly limit. For many posts a new scan needs fewer requests. Picking and the **Otwórz** link work with expired links too.
- The **×** next to a run in **Historia** deletes the list of found posts and its gallery. Hourly caps, the author index and your saved posts on Instagram stay as they were.
- After a checkpoint, challenge or block signal from Instagram the run accepts no more picks.

## Safety Limits & Large Profiles (>1,000 Posts)

To protect your Instagram account when scanning large profiles:

| Preset | Read delay | Write delay | Periodic cooldowns | Hourly caps |
| --- | --- | --- | --- | --- |
| **Bezpieczny (>1k)** (`conservative`, default) | 2.5–5.5 s | 3.5–7.0 s | 25–45 s / 15 pages, 15–30 s / 10 writes | 120 req/h, 40 writes/h |
| **Zrównoważony** (`balanced`) | 1.5–3.2 s | 2.5–5.0 s | 15–25 s / 25 pages, 10–20 s / 15 writes | 180 req/h, 60 writes/h |

- **Shared hourly caps:** The caps count all scans together, not each scan separately, and survive an app restart. A scan started right after another one may therefore pause until earlier requests are an hour old.
- **Circuit-breaker aborts:** Any `checkpoint_required`, `challenge_required`, `login_required`, `sentry_block`, `feedback_required`, HTML login wall, incomplete GraphQL feed response, or missing `has_viewer_saved` schema drift immediately halts the run without unsafe retries and displays the exact **Powód przerwania**.
- **Network errors:** A read request that times out or gets HTTP 429 or 5xx is repeated up to 2 times after a growing wait, within the same hourly caps. An unsave request is never repeated on its own: the run stops and can be resumed.
- **Resumable checkpoints:** Pagination cursors and seen media PKs are stored in local SQLite (`%LOCALAPPDATA%\InstagramUnsave\runs.db` in the packaged `.exe`, `data/runs.db` in source mode) so interrupted runs can be resumed via **Wznów od punktu zatrzymania** (blocked for safety-aborted runs). A run can be resumed or re-verified only with the Instagram account that started it; another account gets HTTP `409 Conflict`.
- **Single active run:** Only one scan can run at a time; concurrent start attempts return HTTP `409 Conflict`. A second copy of the desktop app shows a message and exits.
- **Read-only post-run verification:** Controlled by **Weryfikuj wynik (read-only)** (enabled by default); re-scans posts and reels without write requests to confirm exact before/after counts and detect silent unsave failures, or run later via **Zweryfikuj ponownie (read-only)**.

## Saved Counter & Automatic Local Index (Top Authors)

- **Total saved counter:** During session verification, the app runs a single read-only GraphQL query (`PolarisProfileSavedTabContentQuery`) to display the total item count from **Wszystkie posty** next to the session pill in the top bar (best-effort on transient/schema errors; hard session/checkpoint signals still fail verification and pause background indexing).
- **Automatic non-invasive local index:** Controlled by the **Auto-indeks** toggle in **Top autorzy w zapisanych** (stored per account in local SQLite, never storing cookies). Clicking any author chip fills **Konto docelowe** immediately, and the field suggests all indexed authors as you type. Every profile scan also adds the saved posts it finds, with no extra requests, even with **Auto-indeks** off. Until the index is complete, scanned accounts therefore rank higher than the rest. Unsaving posts in this app removes them from the local index right away. Posts you unsave elsewhere stay in the index.
- **Hard background safety limits (enforced server-side):**
  - `50` items/page, max `6` requests per batch (~300 items) with `4.0–7.5 s` random jitter between pages.
  - Hard rolling cap of `30` requests per 24 hours (~1,500 items/day) and a `25 min` minimum gap between batches (waived only for the initial empty index).
  - Runs automatically on startup and on a quiet randomized `2.5–3.5 h` interval while the app stays open and idle — immediately paused whenever a profile scan or app update starts, and paused for `24 h` (0 retries) on any rate-limit or account-security signal.

## Running Tests

```powershell
# Backend tests (Windows PowerShell)
.venv\Scripts\pytest -v

# Frontend tests & production build
npm --prefix frontend test
npm --prefix frontend run build
```
