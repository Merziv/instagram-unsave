# Instagram Unsave

A Windows app that removes the posts and reels of a chosen profile from your Instagram saved posts, all of them or only the ones you pick from a photo grid. It uses the Instagram session of your Firefox. The interface is in Polish.

## Install

1. Sign in to Instagram in Firefox.
2. Download `InstagramUnsave.exe` from [Releases](https://github.com/Merziv/instagram-unsave/releases) and run it.

## Privacy

- Cookies are read from a temporary copy of Firefox's cookie database and never saved. The one exception is the numeric account ID (`ds_user_id`), which ties runs and the author index to an account.
- At startup the app checks your Instagram session and asks GitHub for a newer version.
- The server listens on `127.0.0.1` only and rejects requests from other sites.
- Photos and videos load straight from Instagram's servers, without cookies.
- Without Edge, Chrome or Brave the app opens in your default browser, which may keep the photos in its cache.
- The history and the author index are in `%LOCALAPPDATA%\InstagramUnsave\runs.db`.

## Notes

- In the grid Shift+click picks a range. In the large view Space picks the post.
- Downloading makes no requests from your account.
- Photo and video links expire after about 4 days. **Odśwież** renews one post for two requests. For many posts a new scan needs fewer.
- **Top autorzy** comes from a local index that reads your saved list in the background, at most 30 requests or about 1,500 posts a day. Scans add the posts they find, so scanned profiles rank too high until the index is complete. Posts you unsave outside the app stay in it.

## Limits

| Preset | Read delay | Write delay | Breaks | Per hour |
| --- | --- | --- | --- | --- |
| **Bezpieczny (>1k)** | 2.5–5.5 s | 3.5–7.0 s | 25–45 s / 15 pages, 15–30 s / 10 writes | 120 requests, 40 writes |
| **Zrównoważony** | 1.5–3.2 s | 2.5–5.0 s | 15–25 s / 25 pages, 10–20 s / 15 writes | 180 requests, 60 writes |

The hourly limits cover all scans together and survive a restart. A checkpoint, challenge or block from Instagram ends the run, and it cannot be resumed.

## Development

Python 3.11+, Node.js 24.15+ and [uv](https://docs.astral.sh/uv/).

```powershell
uv venv
uv pip install -e ".[dev,build]" -c constraints.txt
npm --prefix frontend ci
npm --prefix frontend run build
.venv\Scripts\python.exe desktop_launcher.py
```

Hot reload on `http://127.0.0.1:5173`:

```powershell
.venv\Scripts\uvicorn backend.app.main:create_app --factory --port 8000 --reload
npm --prefix frontend run dev
```

Tests:

```powershell
.venv\Scripts\pytest
npm --prefix frontend test
```

Build into `dist`:

```powershell
.\scripts\build_release.ps1
```

Environment variables: `IG_UNSAVE_DB_PATH`, `IG_UNSAVE_DOWNLOADS_DIR`, `IG_UNSAVE_FRONTEND_DIST`, `IG_UNSAVE_GITHUB_REPO` (`owner/repo`), `IG_UNSAVE_GITHUB_TOKEN`.

Every push to `master` replaces the files in the release of the current version. The app offers an update only when the version number grows. It is set in `pyproject.toml`, `backend/app/version.py` and `frontend/package.json`.
