# Google Photos Live Backup

A personal backup tool for your **own** Google Photos account. It keeps a full local copy of the main timeline and albums, downloads originals, and updates automatically on a schedule.

The official Google Photos Library API can no longer read a user's whole library (since 31 March 2025). This tool therefore uses the same internal web calls that `photos.google.com` uses, with the session from a browser you sign into once. No Google Cloud project, API key, or OAuth client is needed.

> **Unofficial and personal-use only.** This uses undocumented Google endpoints. Google can change them without notice, and automated access may conflict with Google's Terms of Service and can lead to rate limits or account restrictions. Use the default slow pacing, keep it to your own account, and do not share the backup folder: it contains a live browser session.

Requires Python 3.13 or 3.14 only. Full setup steps for Windows 11 are in [setup.md](setup.md). Linux and macOS use `./run.sh` in place of `run.bat`.

## Folder layout

```text
<backup folder>/                         (choose an NTFS folder on the SSD at first run)
├── Library/
│   └── YYYY/MM/
│       ├── IMG_0001.jpg                 one real original file per Google media item
│       ├── IMG_0001 (2).jpg             another item with the same name in the same month
│       ├── IMG_0003.HEIC                live photo still
│       ├── IMG_0003.mov                 live photo motion clip (or companion file from a ZIP)
│       └── IMG_0003.HEIC.gphotos.json   optional sidecar with --sidecars
├── Albums/
│   ├── Trip_ 2024/                      one folder per album
│   │   ├── IMG_0001.jpg                 hard link or relative symlink -> Library/2024/05/IMG_0001.jpg
│   │   └── IMG_0002.HEIC                hard link or relative symlink -> Library/2024/05/IMG_0002.HEIC
│   └── Trip_ 2024 (2)/                  collision-safe name for another album
└── .gphotos-backup/                     keep this folder private
    ├── browser-profile/                  dedicated Chrome profile with the saved Google session
    ├── cookies.json                     session imported by login --cookies (only for that route)
    ├── index.sqlite3                     media records, album memberships, and link methods
    ├── sync.log                          links, warnings, and failure details
    ├── tmp/                              temporary downloads (same drive, atomic moves)
    └── sync.lock                         one backup process per backup folder
```

- A photo in Library and in five albums is stored **once**. Album entries are hard links to the Library file when possible; otherwise they are relative symlinks, and a full copy is the last resort. The chosen method is recorded for each album entry in SQLite and logged.
- The folder name comes from Google's capture time, with upload time as a fallback. Files are named from Google's original filename metadata or the download's `Content-Disposition` header. Illegal Windows characters, reserved device names (`CON`, `NUL`, ...), trailing dots/spaces, and collisions are handled.
- Album folders use a safe version of the album title. Colliding names get ` (2)`, ` (3)`, ...; reserved names get a leading `_`.
- File modification time (and creation time on Windows, best effort) is set to the capture date. `--sidecars` also writes date, title, description, live-photo flag, and motion-clip name to `<file>.gphotos.json`.

## Commands

Windows: `run.bat <command>`. Linux/macOS: `./run.sh <command>`. Both create/reuse `.venv`, install the pinned packages on first use, and run the tool.

| Command | What it does |
|---|---|
| `login [--target FOLDER]` | Opens **normal Google Chrome** (not Playwright-controlled) with the dedicated backup profile. Sign in by hand, finish 2FA/captcha, press Enter. The tool reads the live cookies over a localhost CDP port, closes Chrome, and verifies the saved profile headlessly. |
| `login --cookies FILE [--target FOLDER]` | Alternative when Google blocks the browser sign-in. Imports a Netscape `cookies.txt` exported from your normal browser (signed in at photos.google.com), checks the session, and saves it to `.gphotos-backup/cookies.json`. No browser window opens. |
| `doctor [--target FOLDER] [--delay SEC]` | Runs checks and prints PASS/WARN/FAIL lines. A normal Chrome window opens briefly for the browser check. Never downloads media and never changes `Library/` or `Albums/`. |
| `sync-once [--dry-run] [--light] [--limit N] [--workers N] [--delay SEC] [--sidecars] [--low-space-gb N] [--verbose]` | One pass. Default is a full scan, then downloads and album-link updates. `--dry-run` only scans and reports. `--limit 10` tries ten pending items first. `--light` checks only recent pages and new/changed albums. |
| `watch [--interval SEC] [--full-every-hours H] [--recent-pages N] [--workers N] [--delay SEC] [--sidecars] [--low-space-gb N] [--verbose]` | Runs forever. Quick check every 900 s (15 min) by default; full reconcile every 24 h by default (`--full-every-hours 0` = every pass). |
| `relink [--target FOLDER] [--low-space-gb N] [--verbose]` | No network and no downloads. Converts existing album copies (recorded in the index) into hard links or relative symlinks using the current link policy, and records the method. Needs an existing index. |
| `status [--target FOLDER]` | Shows counts, stored bytes, album count, recorded link methods, account, login route, and last scan times from the local index. No network. |

The first command asks for the backup folder and remembers it in `.gphotos_backup_target` next to `run.bat`. Pass `--target "D:\GooglePhotosBackup"` to skip the question. Use the same target in the Windows scheduled task.

Defaults: `--delay 0.8` seconds between request starts (shared by all workers), `--workers 2` for downloads, `--low-space-gb 2` for the link policy. Pacing is deliberately slow.

Exit codes: `sync-once` returns `0` success, `1` completed with failed items or problems, `2` sign-in/setup problem, `3` another backup process owns the folder. `login` and `relink` use `2` for setup problems and `3` when the folder is busy. `doctor` returns `1` if any check is `FAIL`, otherwise `0` (warnings still return `0`). `watch` stops with code `2` after three sign-in failures in a row; it retries other pass errors after the poll interval.

## Doctor

`run.bat doctor` (or `python -m gphotos_backup doctor`) checks:

1. **browser launch** - installed Google Chrome can open a normal window with the dedicated backup profile; reports the Chrome version. The window closes when the check finishes.
2. **cookie route** - which login route the last login used, and which route reads saved cookies.
3. **saved session** - the profile exists, Google cookies are present, and a light Google Photos startup check accepts the session.
4. **Google Photos API shape** - calls `Z5xsfc` (album list), `lcxiM` (timeline first page), `EWgK9e` (batch media info), and `VrseUb` (item info). If a call broke, the line names it.
5. **write access** - creates, writes, reads back, and deletes one test file in the backup folder root.
6. **disk space** - free space versus the drive size, and a rough estimate from indexed Google sizes versus downloaded bytes. It warns when free space is under 5 GB, under 10% of the drive, or smaller than the estimated remaining download.
7. **link support** - tests hard links and relative symlinks in a temporary folder in the backup folder root, reports the filesystem type, and says whether Windows symlink permission is available (Developer Mode or an elevated process).

Each check prints one line:

```text
PASS browser launch - Google Chrome 131.0.6778.86 opened a normal window with the dedicated backup profile.
PASS cookie route - Login route: normal Chrome with a localhost CDP port. Saved-cookie reads: Playwright headless profile.
PASS saved session - 12 Google cookie(s) found; signed in as you@example.com; light session check passed.
PASS Google Photos API shape - Z5xsfc album list OK (3 album(s)); lcxiM timeline first page OK (25 item(s)); EWgK9e media info OK (1 row(s)); VrseUb item info OK.
PASS write access - Created, wrote, read back, and removed a test file in the backup folder.
PASS disk space - 250.0 GiB free of 1.0 TiB (24% free); library size unknown (no indexed size data yet).
WARN link support - Hard links: yes; relative symlinks: no (Windows symlink permission is missing (Developer Mode is off and the process is not elevated)); filesystem: NTFS; symlink permission: no (Developer Mode is off or the process is not elevated). Fix: Enable Windows Developer Mode (Settings > System > For developers) or run doctor as administrator to allow symlinks. Hard links already work for normal-space album entries.

Summary: 6 passed, 1 warning(s), 0 failed.
Result: PASS with warnings - review the WARN items above.
```

(The values above are examples; your Chrome version, account, free space, and link support can differ.)

- `PASS` means the check worked. `WARN` means something is not ideal but backup can still work. `FAIL` means a required piece is broken or unknown.
- `WARN` and `FAIL` lines end with `Fix: ...` on the same line. The summary is `Summary: X passed, Y warning(s), Z failed.` followed by `Result: PASS...`, `Result: PASS with warnings...`, or `Result: FAIL...`.
- Doctor opens Chrome only for the browser check. If the watcher or another backup process is running, doctor cannot take the lock, so the browser launch check prints `WARN ... Skipped` and does not collide with the watcher. Stop the watcher first for a complete doctor run.
- Doctor never downloads media and never creates, changes, or deletes files in `Library/` or `Albums/`. Its temporary write and link tests live in the backup folder root and are removed in `finally` blocks. It reads the saved profile with Playwright (headless) for the session check and launches normal Chrome only for the version/window check.

## Link policy and low space

Album entries are cheap copies of Library files, never second full downloads.

- **Normal free space:** try a **hard link** first. If a hard link fails, try a **relative symlink**. If both fail, make a **copy** and warn clearly (`link copy` in `sync.log`, a warning count at the end of the pass, and a warning line in the console summary).
- **Low space:** when free space on the backup drive is below `--low-space-gb` (default `2` GB; set `0` to disable this switch), new album entries prefer a **relative symlink** first. If symlinks are unavailable, they still try a hard link, because hard links add no file data. Only if both fail is a copy made, with the same clear warning.
- **Relative symlinks** are created with a target such as `..\Library\2024\05\IMG_0001.jpg` (or `../Library/...`), so moving or copying the whole backup folder keeps album links working.
- **Existing valid links** (hard links or symlinks) are kept and not churned just because the threshold changed. **Existing copies** stay until you run `relink`, or until a normal `sync-once`/`watch` pass runs while low-space mode is active; that pass converts owned copies to links when the filesystem allows it. `relink` never downloads media and requires an existing index.
- **Recording:** every album membership stores its link filenames and a JSON map of filename to method (`hardlink`, `symlink`, `copy`) in `album_items.link_methods`. The pass summary shows new-link counts by method, `status` shows totals by recorded method, and `relink` prints both new counts and totals. The database schema is upgraded automatically from version 1 to 2 and adds the new column; existing links are recorded on the next pass or `relink`.
- A copy can be used on filesystems without hard links (for example exFAT) when symlinks are also unavailable. Run `doctor` to see which link types your folder supports. On Windows, normal users usually need Developer Mode (or an elevated process) for symlinks; hard links do not need that.

## How it works

1. **Sign-in (normal Chrome).** `login` starts installed Google Chrome as a normal process with `--user-data-dir=<backup folder>/.gphotos-backup/browser-profile` and a localhost-only remote debugging port. The tool does not control or automate the sign-in page. You sign in by hand. When you press Enter, the tool reads the cookies Chrome has already decrypted through the DevTools protocol (`Storage.getCookies` on the live browser), validates the session with a light Google Photos request, closes Chrome cleanly, and verifies that the closed profile can be read headlessly. This route works with current Chrome on Windows because Chrome itself handles cookie encryption (DPAPI and app-bound encryption); the tool never decrypts the `Cookies` SQLite file itself. Only if normal Chrome/CDP cannot start or read cookies does `login` print a warning and fall back to a Playwright-controlled persistent window as a last resort. Later runs open the same profile with headless Playwright (no browser window), read its Google cookies, and close it. A missing or expired session raises a clear "run login" error. **Alternative sign-in:** `login --cookies FILE` skips the browser window. You export Google cookies as a Netscape `cookies.txt` from your normal browser (for example with the Get cookies.txt LOCALLY extension), run `login --cookies cookies.txt`, and the tool validates that session and writes it to `.gphotos-backup/cookies.json`. Later runs read that file first. Google blocks Playwright-controlled sign-in windows on purpose, so the cookies route is the recommended fallback when you see "This browser or app may not be secure".
2. **Scan.** The requests client bootstraps `window.WIZ_global_data` from `photos.google.com`, then calls the web UI's `batchexecute` RPCs:
   - `Z5xsfc`: album list, including shared albums.
   - `snAcKc`: album pages, following continuation tokens like scrolling.
   - `lcxiM` with source `3`: main timeline, library and archive together, ordered by taken date.
   - `EzkLib` with the "recently added" filter: new uploads, even when their capture date is old (used by `watch`).
   - `EWgK9e`: batch original filenames and metadata.
   - `VrseUb`, `fDcn4b`, `pLFTfd`: item info, original download URLs, live-photo clip URL, filename/size fallbacks.
3. **Original downloads.** For photos the tool uses the original download URL from `VrseUb` (`data[7]`, then `data[1]`), never a thumbnail/preview size suffix. For videos it uses the `=dv` original-download URL (current responses omit `[1]`/`[7]`; `base=dv` redirects to the original video download). A photo-only `=d` fallback exists for changed responses. If a download is a ZIP (live photos and some motion items), it is unpacked: still goes to the normal Library path, clip(s) are saved beside it, and no file is skipped silently. Missing live-photo clips are reported as failures.
4. **Page-UI fallback.** If the download RPCs give no usable URL or the direct download fails, the tool opens `https://photos.google.com/photo/<media_key>` in a headless browser and triggers the page's native Download action (`Shift+D`), then runs the result through the same ZIP/original pipeline. This is a fallback, not the main path; if the page or shortcut changed, the item is marked failed with a clear error.
5. **No duplicate storage or downloads.** SQLite (`index.sqlite3`) has one `media` row per Google media key, plus `albums` and `album_items`. A `paths` table reserves each library path before a download starts, so two different items never write the same path and a retry after a crash reuses the reserved path. Re-runs only fetch pending/failed items or items whose local file vanished. Album membership changes edit only links, never media downloads.
6. **Atomic and resumable.** Downloads stream into `.gphotos-backup/tmp`, are length-checked, and move into place with an atomic replace. Leftover temp files are removed at the next download phase. Ctrl+C or a crash leaves completed files and SQLite intact; rerun the same command. An item that was fully written before a crash is detected and marked complete without re-downloading.
7. **Watch behavior.** The watcher does a full pass first, then each quick pass: first pages of "recently added" and the normal timeline, the album list, and full rescans of albums that are new or whose title, item count, or modified time changed. A full pass every 24 h catches album deletions, removals, and albums whose changes do not bump those fields. Album links are reconciled on every pass for already-downloaded items.
8. **Album changes.** Removed memberships are pruned only after their old links are removed. A deleted album's folder is removed, but its media stays in `Library/` because Google Photos is not a sync-delete mirror: local originals are never deleted by the tool. Unknown files in an album folder are never overwritten or removed.
9. **Tombs/cleanup.** No tombstones: media records stay in SQLite unless the item's local files go missing (then it becomes pending and is fetched again). Sidecars are optional and not linked into album folders.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

There are 73 offline tests. The original 36 cover RPC payload parsing, the real `batchexecute` envelope against a local fake Google HTTP server, original URL fallbacks, filename/Windows-path handling, hard links, symlink/copy fallback, live photos (separate clip and ZIP), same-name collisions, SQLite reservations, partial download cleanup, crash/resume behavior, album membership changes, deleted albums, dry-run reporting, the page-UI fallback with a fake UI fetcher, single-instance locking, watcher stop-after-three-auth-failures, and a normal watch pass. The new tests cover the CDP WebSocket cookie frame exchange against a local fake WebSocket server, normal-Chrome login and Playwright fallback with mocks, doctor checks and output/exit codes, low-space and normal-space link policy, relative symlinks surviving a folder copy, conversion of copies by `relink` and by low-space sync, link-method recording, and the SQLite schema migration. No test contacts Google, launches a real Chrome window, or uses a real account.

## Limits and what was not verified here

- **Not tested against a live Google account in this build environment.** The RPC shapes and field paths follow current open-source clients (`xob0t/google_photos_web_client`, `Google-Photos-Toolkit`, `trialuser/google-photos-sync` and others) and local fake-server tests, but Google can change them at any time. The page-UI `Shift+D` fallback is implemented from current open-source patterns and tested only with a fake fetcher.
- **Normal Chrome login and Windows cookie decryption were not verified on Windows here.** The design avoids reading or decrypting Chrome's `Cookies` SQLite file: a normal Chrome process with a dedicated profile handles cookie encryption and decryption, and the tool reads cookies from the live browser over a localhost CDP WebSocket. That WebSocket exchange is tested against a local fake server, and the login flow is tested with mocked Chrome objects, but a real Windows Chrome launch, its `DevToolsActivePort`, and app-bound cookie reading were not exercised in this Linux sandbox.
- **Browser launch was not exercised end-to-end in this environment.** No installed Google Chrome was available in the container, and Playwright Chromium could not launch earlier because system libraries (`libglib-2.0.so.0`) were missing. A `doctor` smoke run here reported `FAIL browser launch - Google Chrome was not found` and passed the write, disk, and link checks. On Windows, install Google Chrome for the normal login route; `run.bat` installs Playwright Chromium for saved-cookie reads and the page-UI fallback. On Linux run `.venv/bin/python -m playwright install-deps chromium` if the Playwright browser will not start.
- **Only the default signed-in Google account** is supported. Multi-account account-index selection is not implemented. Use the account you want at `photos.google.com` when logging in.
- **Locked Folder (PIN)** is not reachable through these calls and is not backed up.
- **Partner sharing without an album** is included only when it appears in the main timeline. Shared albums visible in the album list are included.
- **Items uploaded at "Storage saver" quality** cannot be restored to original quality; Google no longer has those original bytes. The tool fetches the best original download Google offers for the item.
- **Edited items:** the direct RPC path fetches Google's original download URL. Google's UI fallback uses the page's Download action, which is the same action a user gets from the page; edited versions and Google's download behavior are controlled by Google.
- **Google Takeout import is not included.** It is optional in the request; Takeout files have no matching media key in a simple way, so importing them without a separate dedup design would create second copies. This tool is the live path, not a Takeout merger.
- **Deleting from Google Photos does not delete local Library files.** Album membership mirrors what is currently visible; local originals are kept as a backup. If you need deletions mirrored, remove them by hand.
- **Page-UI download fallback** is serialized and can be slow because each fallback opens a page in the headless browser. Direct HTTP is the normal route.

## Privacy and cleanup

Treat `<backup folder>\.gphotos-backup\` as a password: `browser-profile/` holds a Google session, and `index.sqlite3` holds metadata. Do not put the backup folder in cloud sync or share it. The localhost debugging port is open only while normal Chrome is running for `login` or the `doctor` browser check; the normal login route never writes cookies to a separate file. If you use `login --cookies FILE`, the imported cookies are saved to `.gphotos-backup/cookies.json`; treat that file as a password too. To drop the saved Google session, close the tool, delete `browser-profile/` (and optionally `sync.lock`); downloaded files and the index remain. To remove everything, delete the tool folder, the backup folder, and the scheduled task.

## Credits

See [CREDITS.md](CREDITS.md).
