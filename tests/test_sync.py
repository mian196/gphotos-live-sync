import io
import json
import os
import shutil
import sqlite3
import tempfile
import threading
import unittest
import zipfile
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from gphotos_backup.api import (
    AlbumListPage,
    AlbumPage,
    AlbumRecord,
    BatchInfo,
    ItemInfo,
    LibraryPage,
    MediaItem,
    PhotosApiError,
)
from gphotos_backup.db import Database
from gphotos_backup.sync import ALBUMS_ROOT, STATE_DIR_NAME, InstanceLock, SyncEngine


def ms(year, month, day, hour=10):
    return int(datetime(year, month, day, hour, tzinfo=timezone.utc).timestamp() * 1000)


def zip_bytes(members):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    return buffer.getvalue()


class FakeAPI:
    def __init__(self):
        self.library_pages = []
        self.recent_pages = []
        self.album_list = []
        self.album_pages = {}
        self.batch = {}
        self.infos = {}
        self.info_errors = {}
        self.exts = {}
        self.fallback_urls = {}
        self.files = {}
        self.headers = {}
        self.fail_counts = Counter()
        self.fetches = Counter()
        self.album_page_calls = Counter()
        self.lock = threading.Lock()

    def clone(self):
        return self

    def iter_library(self, *, source=3, page_size=500, max_pages=None):
        pages = self.library_pages[:max_pages] if max_pages is not None else self.library_pages
        yield from pages

    def iter_recent_uploads(self, *, max_pages=3):
        yield from self.recent_pages[:max_pages]

    def iter_albums(self, page_size=100):
        yield AlbumListPage(albums=list(self.album_list))

    def iter_album_pages(self, album_key, auth_key=None, *, max_pages=None):
        with self.lock:
            self.album_page_calls[album_key] += 1
        yield from self.album_pages.get(album_key, [])

    def get_batch_media_info(self, keys):
        return [self.batch[key] for key in keys if key in self.batch]

    def get_item_info(self, media_key, album_key=None, auth_key=None):
        if media_key in self.info_errors:
            raise self.info_errors[media_key]
        return self.infos[media_key]

    def get_item_info_ext(self, media_key, auth_key=None):
        if media_key not in self.exts:
            raise PhotosApiError("no extended info in fake")
        return self.exts[media_key]

    def get_fallback_download_url(self, media_key, auth_key=None):
        return self.fallback_urls.get(media_key)

    def fetch_original(self, url, tmp_path):
        with self.lock:
            self.fetches[url] += 1
            should_fail = self.fail_counts[url] > 0
            if should_fail:
                self.fail_counts[url] -= 1
        if should_fail:
            Path(tmp_path).write_bytes(b"partial bytes that must not become a file")
            raise PhotosApiError("simulated network failure during download")
        if url not in self.files:
            raise PhotosApiError(f"fake 404 for {url}")
        Path(tmp_path).write_bytes(self.files[url])
        return dict(self.headers.get(url, {"content-type": "application/octet-stream"}))


def add_photo(api, key, name, ts, data=None, *, is_live=False, is_video=False):
    url = f"https://media.test/{key}/original"
    data = data if data is not None else f"{key}-original-bytes".encode()
    api.batch[key] = BatchInfo(
        media_key=key,
        filename=name,
        description=f"description {key}",
        taken_ts=ts,
        tz_offset=0,
        upload_ts=ts + 1000,
        size_bytes=len(data) if not is_live else None,
    )
    api.infos[key] = ItemInfo(
        media_key=key,
        taken_ts=ts,
        tz_offset=0,
        upload_ts=ts + 1000,
        is_video=is_video,
        is_live=is_live,
        video_duration_ms=5000 if is_video else None,
        download_original_url=url,
        base_url=url,
    )
    api.files[url] = data
    api.headers[url] = {"content-type": "video/mp4" if is_video else "image/jpeg"}
    return MediaItem(
        media_key=key,
        taken_ts=ts,
        tz_offset=0,
        upload_ts=ts + 1000,
        is_live=is_live,
        is_video=is_video,
        video_duration_ms=5000 if is_video else None,
    )


def add_video_fallback(api, key, name, ts, data):
    url = f"https://media.test/{key}-base"
    api.batch[key] = BatchInfo(
        media_key=key,
        filename=name,
        description="video",
        taken_ts=ts,
        tz_offset=0,
        upload_ts=ts + 1000,
        size_bytes=len(data),
    )
    # parse_item_info turns a video with no explicit URLs into base + '=dv'. Mirror that here.
    api.infos[key] = ItemInfo(
        media_key=key,
        taken_ts=ts,
        tz_offset=0,
        upload_ts=ts + 1000,
        is_video=True,
        video_duration_ms=5000,
        download_original_url=url + "=dv",
        base_url=url,
    )
    api.files[url + "=dv"] = data
    api.headers[url + "=dv"] = {"content-type": "video/mp4"}
    return MediaItem(
        media_key=key, taken_ts=ts, tz_offset=0, upload_ts=ts + 1000, is_video=True, video_duration_ms=5000
    )


def add_live(api, key, name, ts, still_data, clip_data):
    item = add_photo(api, key, name, ts, still_data, is_live=True)
    clip_url = f"https://media.test/{key}/motion"
    api.infos[key].live_clip_url = clip_url
    api.files[clip_url] = clip_data
    api.headers[clip_url] = {"content-type": "video/quicktime"}
    api.batch[key].size_bytes = len(still_data)
    return item


def add_live_zip(api, key, name, ts, still_data, clip_data):
    url = f"https://media.test/{key}/zip"
    archive = zip_bytes({name: still_data, Path(name).stem + ".mov": clip_data})
    api.batch[key] = BatchInfo(media_key=key, filename=name, taken_ts=ts, tz_offset=0, upload_ts=ts + 1000)
    api.infos[key] = ItemInfo(
        media_key=key,
        taken_ts=ts,
        tz_offset=0,
        upload_ts=ts + 1000,
        is_live=True,
        download_original_url=url,
        live_clip_url=f"https://media.test/{key}/not-used",
        base_url=url,
    )
    api.files[url] = archive
    api.headers[url] = {"content-type": "application/zip", "content-disposition": f'attachment; filename="{name}.zip"'}
    return MediaItem(media_key=key, taken_ts=ts, tz_offset=0, upload_ts=ts + 1000, is_live=True)


def album_page(items, *, title, auth_key, count, next_page_id=None):
    return AlbumPage(items=list(items), next_page_id=next_page_id, title=title, auth_key=auth_key, item_count=count)


class SyncEndToEndTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.target = Path(self.tmp.name) / "backup"
        self.target.mkdir()
        self.db = Database(self.target / STATE_DIR_NAME / "index.sqlite3")
        self.api = FakeAPI()
        self._build_initial_data()

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def _engine(self, **kwargs):
        return SyncEngine(self.target, self.db, self.api, workers=1, sidecars=kwargs.pop("sidecars", True), **kwargs)

    def _build_initial_data(self):
        api = self.api
        self.ts = {
            "A": ms(2024, 5, 1),
            "B": ms(2025, 6, 2),
            "C": ms(2024, 5, 3),
            "D": ms(2024, 7, 4),
            "E": ms(2024, 8, 5),
            "F": ms(2024, 9, 6),
        }
        A = add_photo(api, "A", "IMG_0001.jpg", self.ts["A"], b"A-photo-2024")
        B = add_photo(api, "B", "IMG_0001.jpg", self.ts["B"], b"B-photo-2025")
        C = add_photo(api, "C", "IMG_0002.HEIC", self.ts["C"], b"C-heic-bytes")
        D = add_video_fallback(api, "D", "VID_0001.MP4", self.ts["D"], b"D-video-bytes")
        E = add_live(api, "E", "IMG_0003.HEIC", self.ts["E"], b"E-still-bytes", b"E-motion-clip")
        F = add_live_zip(api, "F", "IMG_0004.HEIC", self.ts["F"], b"F-still-bytes", b"F-motion-clip")
        self.items = {"A": A, "B": B, "C": C, "D": D, "E": E, "F": F}
        api.library_pages = [LibraryPage(items=[A, B, C, D, E, F])]
        api.recent_pages = [LibraryPage(items=[F, E, D, C, B, A])]
        api.album_list = [
            AlbumRecord(album_key="al1", title="Trip: 2024", auth_key="auth-al1", item_count=3, modified_ts=100),
            AlbumRecord(
                album_key="al2", title="Trip? 2024", auth_key="auth-al2", item_count=3, modified_ts=100, is_shared=True
            ),
            AlbumRecord(album_key="al3", title="Family", auth_key="auth-al3", item_count=2, modified_ts=100),
        ]
        api.album_pages = {
            "al1": [
                album_page([A, C], title="Trip: 2024", auth_key="auth-al1", count=3, next_page_id="al1-next"),
                album_page([E], title="Trip: 2024", auth_key="auth-al1", count=3),
            ],
            "al2": [album_page([A, D, F], title="Trip? 2024", auth_key="auth-al2", count=3)],
            "al3": [album_page([A, B], title="Family", auth_key="auth-al3", count=2)],
        }

    def test_full_sync_links_originals_live_photos_and_no_duplicates(self):
        result = self._engine().run(full=True)
        self.assertEqual(result.errors, [])
        self.assertEqual(result.failed, 0)
        self.assertEqual(result.downloaded, 6)
        self.assertEqual(result.new_media, 6)
        self.assertEqual(result.albums, 3)
        self.assertEqual(result.link_new, 10)
        self.assertEqual(result.link_methods, {"hardlink": 10, "symlink": 0, "copy": 0})
        self.assertEqual(result.pending_left, 0)
        self.assertEqual(sum(self.api.fetches.values()), 7)  # six originals + one live motion clip; A was fetched once

        target = self.target
        album_dir = target / ALBUMS_ROOT
        self.assertEqual(
            sorted(path.name for path in album_dir.iterdir()),
            ["Family", "Trip_ 2024", "Trip_ 2024 (2)"],
        )

        # One real library file per item, dated by capture time; duplicate names in other years/months survive.
        lib_a = target / "Library/2024/05/IMG_0001.jpg"
        lib_b = target / "Library/2025/06/IMG_0001.jpg"
        lib_c = target / "Library/2024/05/IMG_0002.HEIC"
        lib_d = target / "Library/2024/07/VID_0001.MP4"
        lib_e = target / "Library/2024/08/IMG_0003.HEIC"
        lib_e_mov = target / "Library/2024/08/IMG_0003.mov"
        lib_f = target / "Library/2024/09/IMG_0004.HEIC"
        lib_f_mov = target / "Library/2024/09/IMG_0004.mov"
        for path in (lib_a, lib_b, lib_c, lib_d, lib_e, lib_e_mov, lib_f, lib_f_mov):
            self.assertTrue(path.is_file(), f"missing library file {path}")
        self.assertEqual(lib_a.read_bytes(), b"A-photo-2024")
        self.assertEqual(lib_b.read_bytes(), b"B-photo-2025")
        self.assertEqual(lib_c.read_bytes(), b"C-heic-bytes")
        self.assertEqual(lib_d.read_bytes(), b"D-video-bytes")
        self.assertEqual(lib_e.read_bytes(), b"E-still-bytes")
        self.assertEqual(lib_e_mov.read_bytes(), b"E-motion-clip")
        self.assertEqual(lib_f.read_bytes(), b"F-still-bytes")
        self.assertEqual(lib_f_mov.read_bytes(), b"F-motion-clip")
        self.assertFalse(lib_f.read_bytes().startswith(b"PK"))

        # Capture times become file modification times.
        for key, path in (("A", lib_a), ("B", lib_b), ("C", lib_c), ("D", lib_d), ("E", lib_e), ("F", lib_f)):
            self.assertAlmostEqual(path.stat().st_mtime, self.ts[key] / 1000.0, delta=1.0)

        # Album entries are hard links to the same inode, so A costs one file of space across three albums.
        for album in ("Trip_ 2024", "Trip_ 2024 (2)", "Family"):
            self.assertTrue(os.path.samefile(lib_a, album_dir / album / "IMG_0001.jpg"), album)
            self.assertEqual(os.stat(lib_a).st_nlink, os.stat(album_dir / album / "IMG_0001.jpg").st_nlink)
        self.assertGreaterEqual(os.stat(lib_a).st_nlink, 4)  # Library + three albums
        self.assertTrue(os.path.samefile(lib_c, album_dir / "Trip_ 2024" / "IMG_0002.HEIC"))
        self.assertTrue(os.path.samefile(lib_d, album_dir / "Trip_ 2024 (2)" / "VID_0001.MP4"))
        self.assertTrue(os.path.samefile(lib_e, album_dir / "Trip_ 2024" / "IMG_0003.HEIC"))
        self.assertTrue(os.path.samefile(lib_e_mov, album_dir / "Trip_ 2024" / "IMG_0003.mov"))
        self.assertTrue(os.path.samefile(lib_f, album_dir / "Trip_ 2024 (2)" / "IMG_0004.HEIC"))
        self.assertTrue(os.path.samefile(lib_f_mov, album_dir / "Trip_ 2024 (2)" / "IMG_0004.mov"))
        self.assertEqual((album_dir / "Family" / "IMG_0001.jpg").read_bytes(), b"A-photo-2024")
        # Two different media items with the same filename in one album get distinct link names, no overwrite.
        self.assertEqual(sorted(p.name for p in (album_dir / "Family").iterdir()), ["IMG_0001 (2).jpg", "IMG_0001.jpg"])
        self.assertTrue(os.path.samefile(lib_b, album_dir / "Family" / "IMG_0001 (2).jpg"))

        # Sidecars are optional metadata files and are not linked into albums.
        sidecar = json.loads((target / "Library/2024/08/IMG_0003.HEIC.gphotos.json").read_text(encoding="utf-8"))
        self.assertEqual(sidecar["media_key"], "E")
        self.assertEqual(sidecar["title"], "IMG_0003.HEIC")
        self.assertTrue(sidecar["is_live_photo"])
        self.assertEqual(sidecar["motion_clip"], "IMG_0003.mov")
        self.assertEqual(sidecar["taken_time_source"], "taken")
        self.assertFalse((album_dir / "Trip_ 2024" / "IMG_0003.HEIC.gphotos.json").exists())

        # SQLite has one record per media key, even though A appears in Library and three albums.
        media = {row["media_key"]: row for row in self.db.all_media()}
        self.assertEqual(len(media), 6)
        self.assertEqual(media["A"]["local_path"], "Library/2024/05/IMG_0001.jpg")
        self.assertEqual(media["E"]["companion_path"], "Library/2024/08/IMG_0003.mov")
        self.assertEqual(media["F"]["companion_path"], "Library/2024/09/IMG_0004.mov")
        self.assertEqual(media["D"]["local_path"], "Library/2024/07/VID_0001.MP4")
        self.assertEqual(self.db.stats()["downloaded"], 6)
        self.assertEqual(self.db.stats()["linked_items"], 8)  # album memberships; 10 files linked in total

        # A second full pass downloads nothing and does not churn links.
        fetches_before = Counter(self.api.fetches)
        second = self._engine().run(full=True)
        self.assertEqual(second.errors, [])
        self.assertEqual(second.downloaded, 0)
        self.assertEqual(second.new_media, 0)
        self.assertEqual(second.link_new, 0)
        self.assertEqual(second.link_removed, 0)
        self.assertEqual(self.api.fetches, fetches_before)

        # Dry run after everything is complete predicts no work and changes nothing.
        report = self._engine().dry_run()
        self.assertEqual(report.new_media, 0)
        self.assertEqual(report.would_download, 0)
        self.assertEqual(report.memberships_to_add, 0)
        self.assertEqual(report.memberships_to_remove, 0)
        self.assertEqual(self.api.fetches, fetches_before)

    def test_light_pass_handles_new_upload_membership_removal_then_full_removes_deleted_album(self):
        first = self._engine().run(full=True)
        self.assertEqual(first.errors, [])
        target = self.target
        album_dir = target / ALBUMS_ROOT
        lib_a = target / "Library/2024/05/IMG_0001.jpg"

        # New photo G has the same filename as A in the same month and joins Family; A leaves Family.
        ts_g = ms(2024, 5, 15)
        G = add_photo(self.api, "G", "IMG_0001.jpg", ts_g, b"G-same-month-photo")
        self.api.library_pages = [LibraryPage(items=[G, *self.items.values()])]
        self.api.recent_pages = [LibraryPage(items=[G, self.items["F"], self.items["E"]])]
        self.api.album_list[2] = AlbumRecord(
            album_key="al3",
            title="Family",
            auth_key="auth-al3",
            item_count=2,
            modified_ts=101,
        )
        self.api.album_pages["al3"] = [album_page([self.items["B"], G], title="Family", auth_key="auth-al3", count=2)]
        fetches_before = Counter(self.api.fetches)

        report = self._engine().dry_run()
        self.assertEqual(report.new_media, 1)
        self.assertEqual(report.new_albums, 0)
        self.assertEqual(report.would_download, 1)
        self.assertEqual(report.memberships_to_add, 1)
        self.assertEqual(report.memberships_to_remove, 1)
        self.assertEqual(self.api.fetches, fetches_before)  # dry run did not fetch

        light = self._engine().run(full=False)
        self.assertFalse(light.full)
        self.assertEqual(light.errors, [])
        self.assertEqual(light.downloaded, 1)
        self.assertEqual(light.new_media, 1)
        self.assertEqual(light.failed, 0)
        self.assertGreaterEqual(light.link_new, 1)
        self.assertEqual(light.link_methods["hardlink"], light.link_new)
        lib_g = target / "Library/2024/05/IMG_0001 (2).jpg"
        self.assertTrue(lib_g.is_file())
        self.assertEqual(lib_g.read_bytes(), b"G-same-month-photo")
        self.assertEqual(lib_a.read_bytes(), b"A-photo-2024")
        self.assertAlmostEqual(lib_g.stat().st_mtime, ts_g / 1000.0, delta=1.0)
        # G's library file is already "IMG_0001 (2).jpg" (A has the plain name in 2024/05).
        # With A gone from Family, B's link returns to the plain name and G links to its own basename.
        self.assertEqual((album_dir / "Family" / "IMG_0001.jpg").read_bytes(), b"B-photo-2025")
        self.assertEqual((album_dir / "Family" / "IMG_0001 (2).jpg").read_bytes(), b"G-same-month-photo")
        self.assertTrue(os.path.samefile(lib_g, album_dir / "Family" / "IMG_0001 (2).jpg"))
        self.assertTrue(
            os.path.samefile(target / "Library/2025/06/IMG_0001.jpg", album_dir / "Family" / "IMG_0001.jpg")
        )
        self.assertFalse((album_dir / "Trip_ 2024" / "IMG_0001 (2).jpg").exists())
        self.assertTrue(os.path.samefile(lib_a, album_dir / "Trip_ 2024" / "IMG_0001.jpg"))
        # Only G's original was fetched. No media file was fetched again for the membership change.
        new_fetches = self.api.fetches - fetches_before
        self.assertEqual(sum(new_fetches.values()), 1)
        self.assertEqual(new_fetches["https://media.test/G/original"], 1)

        # A full pass afterwards finds no pending media and no link churn.
        fetches_before = Counter(self.api.fetches)
        full = self._engine().run(full=True)
        self.assertEqual(full.errors, [])
        self.assertEqual(full.downloaded, 0)
        self.assertEqual(full.new_media, 0)
        self.assertEqual(full.link_new, 0)
        self.assertEqual(full.link_removed, 0)
        self.assertEqual(self.api.fetches, fetches_before)
        self.assertEqual(self.db.stats()["downloaded"], 7)

        # Delete the shared album on Google. Full pass removes its folder/links, never library originals.
        self.api.album_list = [a for a in self.api.album_list if a.album_key != "al2"]
        removed = self._engine().run(full=True)
        self.assertEqual(removed.errors, [])
        self.assertEqual(removed.downloaded, 0)
        self.assertGreaterEqual(removed.link_removed, 4)
        self.assertFalse((album_dir / "Trip_ 2024 (2)").exists())
        self.assertEqual(sorted(p.name for p in album_dir.iterdir()), ["Family", "Trip_ 2024"])
        self.assertTrue((target / "Library/2024/07/VID_0001.MP4").is_file())
        self.assertTrue((target / "Library/2024/09/IMG_0004.HEIC").is_file())
        self.assertTrue((target / "Library/2024/09/IMG_0004.mov").is_file())
        self.assertTrue(lib_a.is_file())
        self.assertTrue(os.path.samefile(lib_a, album_dir / "Trip_ 2024" / "IMG_0001.jpg"))
        self.assertEqual(self.db.stats()["albums"], 2)
        self.assertEqual(self.db.stats()["downloaded"], 7)


class FakeUIFetcher:
    def __init__(self, folder, key, data, filename):
        self.folder = Path(folder)
        self.key = key
        self.data = data
        self.filename = filename
        self.calls = 0

    def fetch(self, media_key):
        if media_key != self.key:
            raise PhotosApiError("fake UI has no such item")
        self.folder.mkdir(parents=True, exist_ok=True)
        self.calls += 1
        tmp = self.folder / f"ui-{media_key}.part"
        tmp.write_bytes(self.data)
        return tmp, {"content-type": "", "content-disposition": f'attachment; filename="{self.filename}"'}


class ResumeAndFallbackTests(unittest.TestCase):
    def _one_item_api(self):
        api = FakeAPI()
        ts = ms(2024, 5, 1)
        item = add_photo(api, "P", "IMG_0001.jpg", ts, b"P-original-bytes")
        api.library_pages = [LibraryPage(items=[item])]
        api.album_list = [AlbumRecord(album_key="a1", title="One", auth_key="auth", item_count=1, modified_ts=1)]
        api.album_pages = {"a1": [album_page([item], title="One", auth_key="auth", count=1)]}
        return api, ts

    def test_partial_download_is_cleaned_and_retry_resumes_then_present_file_is_not_refetched(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "backup"
            api, ts = self._one_item_api()
            url = "https://media.test/P/original"
            api.fail_counts[url] = 1
            with Database(target / STATE_DIR_NAME / "index.sqlite3") as db:
                engine = SyncEngine(target, db, api, workers=1)
                failed = engine.run(full=True)
                self.assertEqual(failed.failed, 1)
                self.assertEqual(failed.downloaded, 0)
                self.assertEqual(len(failed.errors), 1)
                self.assertIn("simulated network failure", failed.errors[0])
                lib_file = target / "Library/2024/05/IMG_0001.jpg"
                self.assertFalse(lib_file.exists())
                self.assertEqual(list((target / STATE_DIR_NAME / "tmp").iterdir()), [])
                self.assertEqual(db.get_media("P")["status"], "failed")
                self.assertFalse((target / "Albums/One").exists())

                retry = engine.run(full=True)
                self.assertEqual(retry.errors, [])
                self.assertEqual(retry.failed, 0)
                self.assertEqual(retry.downloaded, 1)
                self.assertEqual(api.fetches[url], 2)
                self.assertEqual(lib_file.read_bytes(), b"P-original-bytes")
                self.assertTrue(os.path.samefile(lib_file, target / "Albums/One/IMG_0001.jpg"))

                # Simulate a crash after the file was moved into place but before SQLite was marked done.
                db.set_media_paths("P", status="downloading", error="simulated crash")
                resumed = engine.run(full=True)
                self.assertEqual(resumed.errors, [])
                self.assertEqual(resumed.downloaded, 0)
                self.assertEqual(resumed.already_present, 1)
                self.assertEqual(resumed.link_new, 0)
                self.assertEqual(api.fetches[url], 2)  # existing complete file is reused
                self.assertEqual(db.get_media("P")["status"], "downloaded")

    def test_copy_fallback_is_used_when_hardlinks_and_symlinks_are_unavailable(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "backup"
            api, ts = self._one_item_api()
            with Database(target / STATE_DIR_NAME / "index.sqlite3") as db:
                engine = SyncEngine(target, db, api, workers=1)
                with (
                    mock.patch("gphotos_backup.sync.os.link", side_effect=OSError("no hardlinks")),
                    mock.patch("gphotos_backup.sync.os.symlink", side_effect=OSError("no symlinks")),
                ):
                    result = engine.run(full=True)
                    self.assertEqual(result.errors, [])
                    self.assertEqual(result.link_methods, {"hardlink": 0, "symlink": 0, "copy": 1})
                    lib_file = target / "Library/2024/05/IMG_0001.jpg"
                    dest = target / "Albums/One/IMG_0001.jpg"
                    self.assertTrue(dest.is_file())
                    self.assertFalse(dest.is_symlink())
                    self.assertFalse(os.path.samefile(lib_file, dest))
                    self.assertEqual(dest.read_bytes(), b"P-original-bytes")
                    # The copy fallback remains stable on the next pass instead of being churned.
                    with (
                        mock.patch("gphotos_backup.sync.os.link", side_effect=OSError("no hardlinks")),
                        mock.patch("gphotos_backup.sync.os.symlink", side_effect=OSError("no symlinks")),
                    ):
                        second = engine.run(full=True)
                    self.assertEqual(second.errors, [])
                    self.assertEqual(second.link_new, 0)
                    self.assertEqual(second.link_removed, 0)
                    self.assertEqual(api.fetches["https://media.test/P/original"], 1)

    def test_pre_reserved_name_for_two_items_in_same_folder_does_not_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "backup"
            api = FakeAPI()
            ts = ms(2024, 5, 1)
            A = add_photo(api, "A", "same.jpg", ts, b"first")
            B = add_photo(api, "B", "same.jpg", ts + 1000, b"second")
            api.library_pages = [LibraryPage(items=[A, B])]
            with Database(target / STATE_DIR_NAME / "index.sqlite3") as db:
                result = SyncEngine(target, db, api, workers=1).run(full=True)
                self.assertEqual(result.errors, [])
                self.assertEqual(result.downloaded, 2)
                self.assertEqual((target / "Library/2024/05/same.jpg").read_bytes(), b"first")
                self.assertEqual((target / "Library/2024/05/same (2).jpg").read_bytes(), b"second")
                rows = {r["media_key"]: r for r in db.all_media()}
                self.assertEqual(rows["A"]["local_path"], "Library/2024/05/same.jpg")
                self.assertEqual(rows["B"]["local_path"], "Library/2024/05/same (2).jpg")
                self.assertEqual(db.path_owner("Library/2024/05/same.jpg"), "A")
                self.assertEqual(db.path_owner("library/2024/05/SAME.JPG"), "A")

    def test_ui_fallback_downloads_when_item_info_rpc_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "backup"
            api, ts = self._one_item_api()
            api.batch["P"].filename = None
            api.infos.pop("P")
            api.info_errors["P"] = PhotosApiError("VrseUb returned an unexpected shape")
            ui = FakeUIFetcher(Path(tmp) / "ui", "P", b"ui-original-bytes", "UI_0001.jpg")
            with Database(target / STATE_DIR_NAME / "index.sqlite3") as db:
                result = SyncEngine(target, db, api, workers=1, ui_fetcher=ui).run(full=True)
                self.assertEqual(result.errors, [])
                self.assertEqual(result.downloaded, 1)
                self.assertEqual(ui.calls, 1)
                self.assertEqual(api.fetches, Counter())
                lib_file = target / "Library/2024/05/UI_0001.jpg"
                self.assertEqual(lib_file.read_bytes(), b"ui-original-bytes")
                self.assertTrue(os.path.samefile(lib_file, target / "Albums/One/UI_0001.jpg"))
                self.assertEqual(db.get_media("P")["local_path"], "Library/2024/05/UI_0001.jpg")

    def test_ui_fallback_zip_unpacks_live_photo_when_download_urls_are_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "backup"
            api, ts = self._one_item_api()
            api.batch["P"].filename = "LIVE_0001.HEIC"
            archive = zip_bytes({"LIVE_0001.HEIC": b"ui-live-still", "LIVE_0001.mov": b"ui-live-clip"})
            api.infos["P"] = ItemInfo(
                media_key="P",
                taken_ts=ts,
                tz_offset=0,
                upload_ts=ts + 1000,
                is_live=True,
                download_original_url=None,
                download_url=None,
                live_clip_url=None,
                base_url=None,
            )
            ui = FakeUIFetcher(Path(tmp) / "ui", "P", archive, "LIVE_0001.HEIC.zip")
            with Database(target / STATE_DIR_NAME / "index.sqlite3") as db:
                result = SyncEngine(target, db, api, workers=1, ui_fetcher=ui).run(full=True)
                self.assertEqual(result.errors, [])
                self.assertEqual(result.downloaded, 1)
                self.assertEqual(api.fetches, Counter())
                lib_still = target / "Library/2024/05/LIVE_0001.HEIC"
                lib_clip = target / "Library/2024/05/LIVE_0001.mov"
                self.assertEqual(lib_still.read_bytes(), b"ui-live-still")
                self.assertEqual(lib_clip.read_bytes(), b"ui-live-clip")
                self.assertTrue(os.path.samefile(lib_still, target / "Albums/One/LIVE_0001.HEIC"))
                self.assertTrue(os.path.samefile(lib_clip, target / "Albums/One/LIVE_0001.mov"))
                self.assertEqual(result.link_new, 2)

    def test_ui_fallback_used_when_direct_url_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "backup"
            api, ts = self._one_item_api()
            url = "https://media.test/P/original"
            api.fail_counts[url] = 100  # all direct HTTP attempts keep failing
            ui = FakeUIFetcher(Path(tmp) / "ui", "P", b"ui-after-http-failure", "IMG_0001.jpg")
            with Database(target / STATE_DIR_NAME / "index.sqlite3") as db:
                result = SyncEngine(target, db, api, workers=1, ui_fetcher=ui).run(full=True)
                self.assertEqual(result.errors, [])
                self.assertEqual(result.downloaded, 1)
                self.assertEqual(ui.calls, 1)
                self.assertEqual(api.fetches[url], 1)
                lib_file = target / "Library/2024/05/IMG_0001.jpg"
                self.assertEqual(lib_file.read_bytes(), b"ui-after-http-failure")


class LockAndDbTests(unittest.TestCase):
    def test_single_instance_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sync.lock"
            first = InstanceLock(path)
            second = InstanceLock(path)
            self.assertTrue(first.acquire())
            self.assertFalse(second.acquire())
            first.release()
            self.assertTrue(second.acquire())
            second.release()

    def test_meta_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            with Database(Path(tmp) / "index.sqlite3") as db:
                self.assertIsNone(db.get_meta("missing"))
                db.set_meta("key", "value")
                self.assertEqual(db.get_meta("key"), "value")
                db.set_meta("key", None)
                self.assertIsNone(db.get_meta("key"))

    def test_old_index_is_migrated_to_record_link_methods(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "index.sqlite3"
            connection = sqlite3.connect(path)
            connection.executescript(
                "CREATE TABLE album_items (album_key TEXT NOT NULL, media_key TEXT NOT NULL, "
                "link_names TEXT, first_seen_pass INTEGER, last_seen_pass INTEGER, "
                "PRIMARY KEY (album_key, media_key));"
                "PRAGMA user_version=1;"
            )
            connection.commit()
            connection.close()
            with Database(path) as db:
                self.assertEqual(db.link_method_counts(), {"hardlink": 0, "symlink": 0, "copy": 0})
            connection = sqlite3.connect(path)
            try:
                columns = {row[1] for row in connection.execute("PRAGMA table_info(album_items)")}
                version = connection.execute("PRAGMA user_version").fetchone()[0]
            finally:
                connection.close()
            self.assertIn("link_methods", columns)
            self.assertEqual(version, 2)


GIB = 1024**3


def disk_usage(free_gib, total_gib=1000.0):
    free = int(free_gib * GIB)
    total = int(total_gib * GIB)
    return SimpleNamespace(total=total, used=total - free, free=free)


class LinkPolicyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.target = Path(self.tmp.name) / "backup"
        self.target.mkdir()
        self.db = Database(self.target / STATE_DIR_NAME / "index.sqlite3")
        self.addCleanup(self.db.close)
        ts = ms(2024, 5, 1)
        self.api = FakeAPI()
        item = add_photo(self.api, "P", "IMG_0001.jpg", ts, b"P-original-bytes")
        self.api.library_pages = [LibraryPage(items=[item])]
        self.api.album_list = [AlbumRecord(album_key="a1", title="One", auth_key="auth", item_count=1, modified_ts=1)]
        self.api.album_pages = {"a1": [album_page([item], title="One", auth_key="auth", count=1)]}
        self.lib_file = self.target / "Library/2024/05/IMG_0001.jpg"
        self.album_file = self.target / "Albums/One/IMG_0001.jpg"

    def _engine(self, **kwargs):
        kwargs.setdefault("workers", 1)
        return SyncEngine(self.target, self.db, self.api, **kwargs)

    def _album_methods(self):
        rows = self.db.album_media("a1")
        self.assertEqual(len(rows), 1)
        return json.loads(rows[0]["link_methods"] or "{}")

    def test_low_space_uses_relative_symlinks_and_survives_copying_backup_folder(self):
        with (
            mock.patch("gphotos_backup.sync.shutil.disk_usage", return_value=disk_usage(0.5)),
            self.assertLogs("gphotos_backup.sync", level="WARNING") as logs,
        ):
            result = self._engine(low_space_gb=2.0).run(full=True)
        self.assertEqual(result.errors, [])
        self.assertTrue(any("Low disk space" in line for line in logs.output))
        if not self.album_file.is_symlink():
            self.skipTest("relative symlinks are not permitted on this system")
        self.assertEqual(result.link_methods, {"hardlink": 0, "symlink": 1, "copy": 0})
        self.assertEqual(self.lib_file.read_bytes(), b"P-original-bytes")
        self.assertEqual(self.album_file.read_bytes(), b"P-original-bytes")
        link_target = os.readlink(self.album_file)
        self.assertFalse(os.path.isabs(link_target), link_target)
        self.assertEqual(self._album_methods(), {"IMG_0001.jpg": "symlink"})
        self.assertEqual(self.db.link_method_counts(), {"hardlink": 0, "symlink": 1, "copy": 0})

        # Copy the whole backup folder elsewhere. The relative album link must still resolve there.
        moved = Path(self.tmp.name) / "moved-backup"
        shutil.copytree(self.target, moved, symlinks=True)
        moved_album = moved / "Albums/One/IMG_0001.jpg"
        moved_lib = moved / "Library/2024/05/IMG_0001.jpg"
        self.assertTrue(moved_album.is_symlink())
        self.assertEqual(moved_album.read_bytes(), b"P-original-bytes")
        self.assertTrue(os.path.samefile(moved_album, moved_lib))

    def test_low_space_falls_back_to_hardlink_when_symlinks_are_unavailable(self):
        with (
            mock.patch("gphotos_backup.sync.shutil.disk_usage", return_value=disk_usage(0.5)),
            mock.patch("gphotos_backup.sync.os.symlink", side_effect=OSError("no symlinks")),
        ):
            result = self._engine(low_space_gb=2.0).run(full=True)
        self.assertEqual(result.errors, [])
        self.assertEqual(result.link_methods, {"hardlink": 1, "symlink": 0, "copy": 0})
        self.assertFalse(self.album_file.is_symlink())
        self.assertTrue(os.path.samefile(self.lib_file, self.album_file))
        self.assertEqual(self._album_methods(), {"IMG_0001.jpg": "hardlink"})

    def test_low_space_falls_back_to_copy_with_warning_when_both_link_types_fail(self):
        with (
            mock.patch("gphotos_backup.sync.shutil.disk_usage", return_value=disk_usage(0.5)),
            mock.patch("gphotos_backup.sync.os.link", side_effect=OSError("no hardlinks")),
            mock.patch("gphotos_backup.sync.os.symlink", side_effect=OSError("no symlinks")),
            self.assertLogs("gphotos_backup.sync", level="WARNING") as logs,
        ):
            result = self._engine(low_space_gb=2.0).run(full=True)
        self.assertEqual(result.errors, [])
        self.assertEqual(result.link_methods, {"hardlink": 0, "symlink": 0, "copy": 1})
        self.assertTrue(self.album_file.is_file())
        self.assertFalse(self.album_file.is_symlink())
        self.assertFalse(os.path.samefile(self.lib_file, self.album_file))
        self.assertEqual(self.album_file.read_bytes(), b"P-original-bytes")
        self.assertEqual(self._album_methods(), {"IMG_0001.jpg": "copy"})
        copy_warnings = [line for line in logs.output if "link copy" in line]
        self.assertEqual(len(copy_warnings), 1)
        self.assertIn("low disk space", copy_warnings[0])

    def test_normal_space_copy_fallback_is_stable_and_warns(self):
        with (
            mock.patch("gphotos_backup.sync.shutil.disk_usage", return_value=disk_usage(500.0)),
            mock.patch("gphotos_backup.sync.os.link", side_effect=OSError("no hardlinks")),
            mock.patch("gphotos_backup.sync.os.symlink", side_effect=OSError("no symlinks")),
            self.assertLogs("gphotos_backup.sync", level="WARNING") as logs,
        ):
            first = self._engine(low_space_gb=2.0).run(full=True)
        self.assertEqual(first.errors, [])
        self.assertEqual(first.link_methods, {"hardlink": 0, "symlink": 0, "copy": 1})
        self.assertEqual(self._album_methods(), {"IMG_0001.jpg": "copy"})
        self.assertTrue(
            any("link copy" in line and "hard links and symlinks are unavailable" in line for line in logs.output)
        )
        # A later normal pass keeps the existing copy and records its method without churning it.
        second = self._engine(low_space_gb=2.0).run(full=True)
        self.assertEqual(second.errors, [])
        self.assertEqual(second.link_new, 0)
        self.assertEqual(second.link_removed, 0)
        self.assertEqual(self._album_methods(), {"IMG_0001.jpg": "copy"})

    def test_relink_converts_existing_copies_and_updates_recorded_methods(self):
        with (
            mock.patch("gphotos_backup.sync.shutil.disk_usage", return_value=disk_usage(500.0)),
            mock.patch("gphotos_backup.sync.os.link", side_effect=OSError("no hardlinks")),
            mock.patch("gphotos_backup.sync.os.symlink", side_effect=OSError("no symlinks")),
        ):
            first = self._engine(low_space_gb=2.0).run(full=True)
        self.assertEqual(first.link_methods["copy"], 1)
        self.assertFalse(os.path.samefile(self.lib_file, self.album_file))
        fetches_before = Counter(self.api.fetches)

        engine = self._engine(low_space_gb=2.0, convert_existing_copies=True)
        with mock.patch("gphotos_backup.sync.shutil.disk_usage", return_value=disk_usage(500.0)):
            relinked = engine.relink()
        self.assertEqual(relinked.errors, [])
        self.assertEqual(relinked.downloaded, 0)
        self.assertEqual(relinked.link_new, 1)
        self.assertEqual(relinked.link_removed, 0)
        self.assertEqual(relinked.link_methods, {"hardlink": 1, "symlink": 0, "copy": 0})
        self.assertFalse(self.album_file.is_symlink())
        self.assertTrue(os.path.samefile(self.lib_file, self.album_file))
        self.assertEqual(self._album_methods(), {"IMG_0001.jpg": "hardlink"})
        self.assertEqual(self.db.link_method_counts(), {"hardlink": 1, "symlink": 0, "copy": 0})
        self.assertEqual(self.api.fetches, fetches_before)  # relink never downloads

        again = engine.relink()
        self.assertEqual(again.errors, [])
        self.assertEqual(again.link_new, 0)
        self.assertEqual(again.link_removed, 0)
        self.assertEqual(self.db.link_method_counts(), {"hardlink": 1, "symlink": 0, "copy": 0})

    def test_low_space_sync_converts_existing_copies_without_refetching(self):
        with (
            mock.patch("gphotos_backup.sync.shutil.disk_usage", return_value=disk_usage(500.0)),
            mock.patch("gphotos_backup.sync.os.link", side_effect=OSError("no hardlinks")),
            mock.patch("gphotos_backup.sync.os.symlink", side_effect=OSError("no symlinks")),
        ):
            self.assertEqual(self._engine(low_space_gb=2.0).run(full=True).link_methods["copy"], 1)
        fetches_before = Counter(self.api.fetches)
        with mock.patch("gphotos_backup.sync.shutil.disk_usage", return_value=disk_usage(0.5)):
            result = self._engine(low_space_gb=2.0).run(full=True)
        self.assertEqual(result.errors, [])
        self.assertEqual(result.downloaded, 0)
        self.assertEqual(result.link_methods["copy"], 0)
        self.assertEqual(result.link_methods["hardlink"] + result.link_methods["symlink"], 1)
        self.assertTrue(result.link_new >= 1)
        self.assertTrue(os.path.samefile(self.lib_file, self.album_file))
        expected = "symlink" if self.album_file.is_symlink() else "hardlink"
        self.assertEqual(self._album_methods(), {"IMG_0001.jpg": expected})
        self.assertEqual(sum((self.api.fetches - fetches_before).values()), 0)


if __name__ == "__main__":
    unittest.main()
