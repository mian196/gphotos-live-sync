# Setup (Windows 11)

This guide sets up the tool, signs in once in normal Google Chrome, runs the first backup, checks the setup with `doctor`, and starts the watcher at Windows logon. It does not need admin rights. Linux and macOS steps are at the end.

The tool code stays in this repo folder. Backup data goes in a second folder you choose at first run, for example `D:\GooglePhotosBackup`. Choose a short **NTFS** folder on the SSD. Everything for the backup stays in that folder so album links do not cross drives.

## 1. Install Python and Google Chrome

1. Open <https://www.python.org/downloads/windows/> and download Python 3.13 or 3.14. Only these versions are supported.
2. Run the installer. Tick **Add python.exe to PATH**, then click **Install Now**. The default per-user install is fine.
3. Open a new Command Prompt (press `Win`, type `cmd`, press Enter) and check:

   ```bat
   py --version
   ```

   It must print `Python 3.13` or `Python 3.14`. If `py` is not found, close the Command Prompt, open a new one, and try again. If it still fails, reinstall Python and tick **Add python.exe to PATH**.
4. Install Google Chrome from <https://www.google.com/chrome/> if it is not installed. Normal login opens Google Chrome with its own backup profile; it does not touch your everyday Chrome profile. If Chrome is missing, `login` prints a warning and falls back to a Playwright-controlled browser window. `run.bat` also installs Playwright Chromium on first run for saved-cookie reads and the page-download fallback.

## 2. First login (one time, normal Chrome window)

Keep the repo folder separate from the backup folder. Do not put the backup folder inside OneDrive or another synced folder: `.gphotos-backup\browser-profile` holds a live Google session.

1. Open a Command Prompt in the repo folder (the folder that contains `run.bat`).
2. Run:

   ```bat
   run.bat login
   ```

3. The first run creates `.venv`, installs the Python packages, and downloads Playwright Chromium. This can take a few minutes and needs internet access.
4. When asked, type the backup folder and press Enter, for example:

   ```text
   Backup folder (for example D:\GooglePhotosBackup): D:\GooglePhotosBackup
   ```

   Type it without quotes unless the path contains spaces. The tool remembers this folder in `.gphotos_backup_target`. Later commands reuse it unless you pass `--target`.

5. A normal **Google Chrome** window opens at `photos.google.com`. It uses the dedicated profile folder `D:\GooglePhotosBackup\.gphotos-backup\browser-profile`, not your everyday Chrome profile. The tool does **not** control or automate this window.
6. Sign in by hand with the Google account you want to back up. Complete any 2FA prompt or captcha **in that Chrome window**.
7. Wait until your Google Photos library is visible in Chrome. Then go back to the Command Prompt and press Enter.
8. The tool reads the cookies Chrome has already decrypted through a localhost-only debugging port, checks the Google Photos session, closes Chrome cleanly, and verifies that the saved profile can be read headlessly. Wait for `Signed in as: ...` and `Login saved.` If the tool says the session is not ready yet, finish the prompt in Chrome, wait for the library to load, and press Enter again.

The password is never typed into this tool. There is no Google Cloud project, API key, or OAuth client. After this, normal runs read the saved profile headlessly with no browser window.

Chrome may show a notice about remote debugging while the login window is open. The tool uses a localhost port only to read cookies from the live browser and closes Chrome when you finish. It never reads or decrypts Chrome's `Cookies` database file directly. If normal Chrome or the debugging port is unavailable, the console prints a warning and falls back to a Playwright-controlled window as a last resort. Run `doctor` after login to see which cookie route was recorded.

### Alternative: import cookies.txt from your normal browser

Use this when Google says "This browser or app may not be secure" or a browser window cannot open. Google blocks sign-in from automated browsers, so do the sign-in in your everyday browser instead.

1. In your normal browser, install the **Get cookies.txt LOCALLY** extension (Chrome Web Store) or another cookie export extension. Allow it to run in Incognito windows.
2. Open a new Incognito window and sign in at <https://photos.google.com/>. Wait until your library is visible.
3. With the Google Photos tab open, click the **Get cookies.txt LOCALLY** icon and choose **Export all cookies** (or export from the Google Photos tab). Save the file as `cookies.txt` in Downloads. Keep the file out of shared folders.
4. Check that the file is not empty: open it in Notepad and look for lines with `google.com`.
5. Close the Incognito window. Treat `cookies.txt` like a password: delete it after import and do not share it.
6. In the tool Command Prompt, run:

   ```bat
   run.bat login --cookies "%USERPROFILE%\Downloads\cookies.txt"
   ```

   On Linux/macOS use `./run.sh login --cookies ~/Downloads/cookies.txt`. The tool checks the session, prints `Signed in as: ...`, and saves the cookies to `<backup folder>\.gphotos-backup\cookies.json`. Later runs read that file first. No browser window opens for this route.

To switch back to the normal Chrome route later, run `run.bat login` without `--cookies`; the old `cookies.json` is removed on success.

## 3. Check the setup with doctor

Run:

```bat
run.bat doctor
```

A normal Chrome window opens briefly for the browser check and then closes. Doctor prints one line per check in this format:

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

- Each check starts with `PASS`, `WARN`, or `FAIL`, then the check name, a dash, and a one-line reason.
- `WARN` and `FAIL` lines end with `Fix: ...` on the same line. The last two lines are the short summary and result. Doctor exits with code `1` if any check is `FAIL`; warnings still exit with `0`.
- `browser launch` needs installed Google Chrome. `cookie route` shows which route login used and which route reads saved cookies. `saved session` validates the saved cookies against Google Photos. `Google Photos API shape` names the exact call if one broke. `write access`, `disk space`, and `link support` test the backup folder itself.
- Doctor never downloads media and never changes `Library/` or `Albums/`. Its temporary test file and link-test folder are in the backup folder root and are removed when the check finishes.
- Stop the watcher before running doctor. If another backup process is using the profile, the `browser launch` check is skipped with `WARN` so it does not collide with the watcher; all other checks still run.
- On Windows without Developer Mode or an elevated prompt, `link support` usually reports hard links working and symlinks not permitted. That is a warning, not a failure: normal-space album entries use hard links, and low-space mode uses relative symlinks when permitted, otherwise hard links, and copies only as a last resort.

## 4. First backup

In the same Command Prompt (or a new one opened in the tool folder):

```bat
run.bat sync-once --dry-run
```

This scans Google and prints counts only. It downloads nothing and changes no index rows.

For a small real test:

```bat
run.bat sync-once --limit 10
```

Then start the first full backup:

```bat
run.bat sync-once
```

You can stop with `Ctrl+C` at any time. Finished files and the index are kept. Run the same command again to resume. A large library can take hours because requests are spaced out on purpose. Keep the laptop awake until it finishes.

Check progress with:

```bat
run.bat status
```

To use extra metadata sidecar files (date and title as `<file>.gphotos.json`), add `--sidecars` to `sync-once` and `watch`. The setting is remembered in the index after the first use.

Open `D:\GooglePhotosBackup\Library\` for the originals and `D:\GooglePhotosBackup\Albums\` for album views. On an NTFS folder, album files are hard links to the Library originals, so a photo in several albums uses the space of one file. Check the `Album links` summary line to see how many new entries were hard links, symlinks, or copies. `run.bat status` shows totals by recorded link method.

### Low space and album copies

- Normal free space: album entries try a hard link first, then a relative symlink if a hard link fails, then a copy if both fail. Copies produce a warning and use extra disk space.
- Low free space: when free space on the backup drive is below `--low-space-gb` (default `2` GB), new album entries prefer a relative symlink first, then a hard link, then a copy. Set `--low-space-gb 0` to disable the low-space switch. Add the option to `sync-once`, `watch`, or `relink` as needed.
- Relative symlinks use paths such as `..\Library\2024\05\IMG_0001.jpg`, so moving or copying the whole backup folder keeps album links working.
- If album entries are already copies and you later fix link support (for example, move to NTFS or enable Developer Mode), convert them with:

  ```bat
  run.bat relink
  ```

  `relink` downloads nothing and needs an existing index. A sync pass also converts existing copies automatically while low-space mode is active.

If a run ends with problems, read the list it prints and `D:\GooglePhotosBackup\.gphotos-backup\sync.log`. Run `run.bat sync-once` again to retry failed items.

## 5. Schedule the watcher at Windows logon

Test the watcher once in the Command Prompt first:

```bat
run.bat watch
```

It does a full catch-up pass, then checks every 15 minutes. Press `Ctrl+C` to stop it after you see it start correctly.

Now open Task Scheduler: press `Win+R`, type `taskschd.msc`, press Enter. Select **Task Scheduler Library** in the left tree, then click **Create Task...** on the right (not **Create Basic Task...**).

### General tab

- **Name:** `Google Photos Backup Watcher`
- Select **Run only when user is logged on**. This is required for the browser profile and needs no stored password or admin rights.
- Leave **Run with highest privileges** unchecked.
- Optional: tick **Hidden** if you do not want the console window on screen at logon. The watcher still writes to `sync.log`.

### Triggers tab

- Click **New...**
- **Begin the task:** `At log on`
- **Specific user:** select your Windows account.
- Tick **Delay task for:** and choose `1 minute` so the network is ready.
- Ensure **Enabled** is ticked, then click **OK**.

### Actions tab

- Click **New...**
- **Action:** `Start a program`
- **Program/script:** the full path of `run.bat` in your repo folder (wrap it in quotes if the path has spaces).
- **Add arguments:** `watch --interval 900 --target "D:\GooglePhotosBackup"` (use your real backup folder; keep the quotes). To change the low-space link threshold, add `--low-space-gb 2` (or another number).
- **Start in:** the same repo folder (without quotes unless it has spaces).
- Click **OK**.

`900` seconds is 15 minutes. The watcher also does a full scan every 24 hours. To change that, add `--full-every-hours 12` to **Add arguments**.

### Conditions tab

- Uncheck **Start the task only if the computer is on AC power** so the laptop still backs up on battery.
- Uncheck **Stop if the computer switches to battery power**.
- If there is a network section with **Start only if the following network connection is available**, uncheck it or set it to **Any connection**.
- Leave **Wake the computer to run this task** unchecked.

### Settings tab

- Tick **Allow task to be run on demand**.
- Set **If the task is already running, then the following rule applies** to **Do not start a new instance**.
- Optional: tick **If the task fails, restart every** `5 minutes`, up to `3 times`.
- Uncheck **Stop the task if it runs longer than** so the watcher can run forever.
- Click **OK** to save the task.

### Test the scheduled task

1. In Task Scheduler, right-click **Google Photos Backup Watcher** and click **Run**.
2. Wait about one minute. Run `run.bat status` in the tool folder. Open `D:\GooglePhotosBackup\.gphotos-backup\sync.log` and check that a pass starts or finishes.
3. While the watcher is running, the task's **Last Run Result** can show `0x41301` (task is running). That is normal.
4. To stop it, right-click the task and click **End**. It starts again at your next logon, or click **Run** to start it now.
5. To see console output at logon, untick **Hidden** on the General tab. Task Scheduler still starts the task only when you are logged on.

The watcher uses a lock file, so starting it twice or running `sync-once` while it runs is safe: the second process exits with a clear "already running" message. `login`, `relink`, and `doctor` also respect this lock. Stop the watcher task before running `login` or a complete `doctor` check.

## 6. When you need to sign in again

Google sessions expire after a long time or after a password change. Watcher and sync runs detect an expired session and tell you to run `login` again. The watcher stops after three sign-in failures in a row and logs a clear message. To fix it:

1. In Task Scheduler, select **Google Photos Backup Watcher** and click **End** if it is still running.
2. In the tool Command Prompt, run `run.bat login` and sign in again in the normal Chrome window as in step 2.
3. Run `run.bat doctor` to confirm the browser, cookie route, and saved session checks pass.
4. In Task Scheduler, right-click the task and click **Run** (or log off and on again).

Do not run `login` while the watcher is running; stop the task first. If you see `Chrome exited before it opened the backup profile` or `profile is busy`, close any other Chrome window that uses the backup profile, then run `login` again.

## 7. Linux and macOS

Python 3.13 or 3.14 is required. Only these versions are supported. Install Google Chrome for the normal login route.

From the repo folder:

```bash
./run.sh login
./run.sh doctor
./run.sh sync-once --dry-run
./run.sh sync-once
./run.sh watch
```

`run.sh` creates `.venv` and installs the packages and Playwright Chromium on first use. On Linux, if the headless browser or fallback window does not start because system libraries are missing, run:

```bash
.venv/bin/python -m playwright install-deps chromium
```

That command may ask for `sudo`. As on Windows, `login` opens normal Google Chrome; if Chrome is not installed it prints a warning and falls back to a Playwright browser window. Later runs read the saved profile headlessly with no window. Use `cron` or a user `systemd` service to run `./run.sh watch` at login if you want automatic updates.

## Troubleshooting

| What you see | What to do |
|---|---|
| `No saved Google session yet` or sign-in messages | Run `run.bat login` in a Command Prompt and press Enter in the console only after the Google Photos library is fully visible in the Chrome window. |
| `Normal Chrome with a localhost CDP port is not available ... Falling back to the Playwright browser window` | Install Google Chrome (or set `GPB_CHROME_PATH` to `chrome.exe`), close other Chrome windows that use the backup profile, then run `run.bat login` again. `doctor` will show the cookie route as Playwright fallback until you do. |
| Google says "This browser or app may not be secure" | You are signing in from the Playwright-controlled fallback window, which Google blocks on purpose. Close that window. Option A: install or update Google Chrome, make sure no other window uses the backup profile, then run `run.bat login` again and sign in in the normal Chrome window. Option B: use `run.bat login --cookies FILE` with a cookies.txt exported from your normal browser (see step 2, Alternative). Do not set `GPB_BROWSER_CHANNEL=chromium` for sign-in: Playwright's bundled Chromium is blocked too. If the error repeats, delete `<backup folder>\.gphotos-backup\browser-profile` and run `run.bat login` again. |
| `Chrome exited before it opened the backup profile` or profile is busy | Another Chrome window may still use `.gphotos-backup\browser-profile`, or the watcher is running. Close that window or end the watcher task, then run `login` (or `doctor`) again. |
| `Another backup process is already running` | The watcher task or another backup command is using the backup folder. Wait, or end the watcher task first. |
| Watcher stopped: sign-in failed 3 times | Follow section 6. It stops on purpose instead of retrying forever. |
| `doctor` says `FAIL browser launch` | Install Google Chrome or set `GPB_CHROME_PATH`, close Chrome windows that use the backup profile, and run `doctor` again. |
| `doctor` says `WARN cookie route ... Playwright fallback` | Normal Chrome login did not run. Install Google Chrome, stop the watcher, and run `login` again. |
| `doctor` says `FAIL saved session` | Run `run.bat login` and sign in again in the Chrome window. If it repeats, check the internet connection and run `doctor` again. |
| `doctor` says `FAIL Google Photos API shape` and names a call | Google may have changed its internal web API. The line names the broken call (`Z5xsfc`, `lcxiM`, `EWgK9e`, or `VrseUb`). Update the tool code; download-URL failures still try the browser page fallback, and if that also fails the item is marked failed and logged, not skipped silently. |
| `doctor` says `WARN link support` with symlinks not permitted | On Windows, enable **Developer Mode** (Settings > System > For developers) or run doctor from an administrator prompt to allow symlinks. Hard links already work for normal-space album entries; low-space mode uses relative symlinks when permitted, otherwise hard links, and copies only if both fail. |
| Album files are copies, not links | Run `run.bat doctor` to see the link support line. The backup folder may be on exFAT/FAT, or symlinks may not be permitted. Move to an NTFS folder and/or enable Developer Mode, then run `run.bat relink`. The log records `link copy` and the summary shows the copy count. |
| `WARN disk space` in doctor | Free space is low (under 5 GB, under 10% of the drive, or less than the estimated remaining download). Free space on the SSD and run `run.bat sync-once` again. Below `--low-space-gb` (default 2 GB), new album entries prefer relative symlinks. |
| Disk is full or downloads fail | Free space on the SSD and run `run.bat sync-once` again. Failed items are retried; finished files are kept. |
| Backup looks incomplete after a crash | Run `run.bat sync-once` again. Temporary files are cleaned up, reserved paths are reused, and completed files are not downloaded twice. |

## Limits to know

- This is for your own account. It does not bypass 2FA, captchas, or Google security checks.
- Locked Folder items are not backed up.
- Deleting an item in Google Photos does not delete the local Library copy. Album links mirror current album membership, but local originals stay as a backup.
- Google Takeout import is not included.
- Items stored by Google in "Storage saver" quality cannot be downloaded at original quality because Google no longer has the original bytes.
- Only the default signed-in Google account is used.
