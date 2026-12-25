import json
import unittest
from datetime import datetime, timezone

from gphotos_backup.api import (
    PhotosApiError,
    extract_rpc_payload,
    parse_album_list_page,
    parse_album_page,
    parse_batch_media_info,
    parse_item_info,
    parse_item_info_ext,
    parse_library_page,
    parse_media_item,
    parse_recent_page,
)
from gphotos_backup.paths import (
    capture_datetime,
    extension_for_content_type,
    filename_from_content_disposition,
    parse_wiz_global_data,
    sanitize_album_name,
    sanitize_filename,
    split_collision_name,
    unique_component,
)


def library_item(key, taken=1700000000000, ext=None):
    item = [key, ["https://thumb", 4000, 3000], taken, "dedup-" + key, 0, taken + 1000, None, None, None]
    if ext is not None:
        item.append(ext)
    return item


class ParserTests(unittest.TestCase):
    def test_library_page_flags_and_paging(self):
        data = [
            [
                library_item("VID", ext={"76647426": [5000]}),
                library_item("LIVE", ext={"146008172": [0, 1500]}),
                library_item("PLAIN"),
            ],
            "NEXT",
            1699999999000,
        ]
        page = parse_library_page(data)
        self.assertEqual([i.media_key for i in page.items], ["VID", "LIVE", "PLAIN"])
        self.assertEqual(page.next_page_id, "NEXT")
        self.assertEqual(page.last_item_timestamp, 1699999999000)
        self.assertTrue(page.items[0].is_video)
        self.assertEqual(page.items[0].video_duration_ms, 5000)
        self.assertFalse(page.items[0].is_live)
        self.assertTrue(page.items[1].is_live)
        self.assertFalse(page.items[1].is_video)
        self.assertIsNone(page.items[2].video_duration_ms)

    def test_recent_page_and_empty_token(self):
        page = parse_recent_page([[library_item("R1")], ""])
        self.assertEqual(len(page.items), 1)
        self.assertIsNone(page.next_page_id)

    def test_bad_library_shape_fails_loudly(self):
        with self.assertRaises(PhotosApiError):
            parse_library_page(None)
        with self.assertRaises(PhotosApiError):
            parse_library_page({"not": "a list"})
        with self.assertRaises(PhotosApiError):
            parse_media_item(["", ["thumb"]])

    def test_album_list_fields(self):
        meta_block = [None, "Trip: 2024", [None, None, None, None, 111, 222, 333, None, None, 999], 5, True, "AUTH"]
        album_item = [
            "ALB1",
            ["https://cover"],
            None,
            None,
            None,
            None,
            ["ACTOR"],
            None,
            None,
            None,
            None,
            {"72930366": meta_block},
        ]
        page = parse_album_list_page([[album_item], "TOK2"])
        self.assertEqual(page.next_page_id, "TOK2")
        album = page.albums[0]
        self.assertEqual(album.album_key, "ALB1")
        self.assertEqual(album.title, "Trip: 2024")
        self.assertEqual(album.auth_key, "AUTH")
        self.assertEqual(album.item_count, 5)
        self.assertTrue(album.is_shared)
        self.assertEqual(album.modified_ts, 999)
        with self.assertRaises(PhotosApiError):
            parse_album_list_page(None)

    def test_album_page_fields_and_empty_token(self):
        listing = library_item("K1", ext={"76647426": [9000]})
        meta = [
            None,
            "My Album",
            None,
            None,
            None,
            ["owner"],
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            "PAGE_AUTH",
            None,
            7,
        ]
        page = parse_album_page([None, [listing], "", meta])
        self.assertIsNone(page.next_page_id)
        self.assertEqual(page.title, "My Album")
        self.assertEqual(page.auth_key, "PAGE_AUTH")
        self.assertEqual(page.item_count, 7)
        self.assertTrue(page.items[0].is_video)
        with self.assertRaises(PhotosApiError):
            parse_album_page(None)
        with self.assertRaises(PhotosApiError):
            parse_album_page([])

    def test_batch_media_info(self):
        rows = [
            [
                "K1",
                [None, None, "A description", "IMG_0001.JPG", None, None, 1700000000123, 3600000, 1700000001000, 4321],
            ],
            ["K2", [None, None, None, "clip.mov"]],
        ]
        infos = parse_batch_media_info([[None, rows]])
        self.assertEqual(infos[0].media_key, "K1")
        self.assertEqual(infos[0].filename, "IMG_0001.JPG")
        self.assertEqual(infos[0].description, "A description")
        self.assertEqual(infos[0].taken_ts, 1700000000123)
        self.assertEqual(infos[0].size_bytes, 4321)
        self.assertEqual(infos[1].filename, "clip.mov")
        with self.assertRaises(PhotosApiError):
            parse_batch_media_info({"bad": True})

    def _info(self, row, download=None, original=None, thumb="https://thumb"):
        data = [row, download, None, None, None, None, None, original, None, None, None, None, thumb]
        return parse_item_info(data)

    def test_item_info_photo_uses_original_url_first(self):
        row = ["P1", ["https://base/p", 4000, 3000], 1700000000000, "d", 0, 1700000001000] + [None] * 10
        info = self._info(row, download="https://fife/download", original="https://lh3/original")
        self.assertEqual(info.primary_urls(), ["https://lh3/original", "https://fife/download"])
        self.assertFalse(info.is_video)
        self.assertFalse(info.is_live)

    def test_item_info_live_photo_has_clip_url(self):
        ext = {"146008172": [0, 1500, None, "https://live/clip.mov"]}
        row = ["L1", ["https://base/l", 4000, 3000], 1700000000000, "d", 0, 1700000001000] + [None] * 10
        row[9] = ext
        info = self._info(row, download="https://still/original")
        self.assertTrue(info.is_live)
        self.assertFalse(info.is_video)
        self.assertEqual(info.live_clip_url, "https://live/clip.mov")
        self.assertEqual(info.primary_urls(), ["https://still/original"])

    def test_item_info_video_falls_back_to_dv_url(self):
        ext = {"76647426": [12000]}
        row = ["V1", ["https://base/v", 1920, 1080], 1700000000000, "d", 0, 1700000001000] + [None] * 10
        row[9] = ext
        info = self._info(row, download=None, original=None)
        self.assertTrue(info.is_video)
        self.assertEqual(info.video_duration_ms, 12000)
        self.assertEqual(info.primary_urls(), ["https://base/v=dv"])

    def test_item_info_photo_fallback_d_parameter_when_urls_disappear(self):
        row = ["P2", ["https://base/p", 4000, 3000], 1700000000000, "d", 0, 1700000001000] + [None] * 10
        info = self._info(row, download=None, original=None)
        self.assertEqual(info.primary_urls(), ["https://base/p=d"])
        with self.assertRaises(PhotosApiError):
            self._info(None)

    def test_item_info_ext(self):
        ext = parse_item_info_ext([["K1", "desc", "IMG.HEIC", 1700000000000, -18000000, 9876, 10, 20]])
        self.assertEqual(ext.filename, "IMG.HEIC")
        self.assertEqual(ext.taken_ts, 1700000000000)
        self.assertEqual(ext.size_bytes, 9876)
        with self.assertRaises(PhotosApiError):
            parse_item_info_ext([[]])

    def test_extract_rpc_payload_chunked_and_errors(self):
        envelope = [["wrb.fr", "Z5xsfc", json.dumps([["ALB"], None]), None, None, None, "generic"]]
        body = ")]}'\n\n42\n" + json.dumps(envelope) + "\n"
        self.assertEqual(extract_rpc_payload(body, "Z5xsfc"), [["ALB"], None])
        error_envelope = [["wrb.fr", "Z5xsfc", None, None, None, [3], "generic"]]
        with self.assertRaises(PhotosApiError):
            extract_rpc_payload(json.dumps(error_envelope), "Z5xsfc")
        with self.assertRaises(PhotosApiError):
            extract_rpc_payload("<html>login</html>", "Z5xsfc")
        with self.assertRaises(PhotosApiError):
            extract_rpc_payload(json.dumps(envelope), "lcxiM")


class PathTests(unittest.TestCase):
    def test_sanitize_filename(self):
        self.assertEqual(sanitize_filename("C:\\Users\\me\\..\\photo<1>.jpg"), "photo_1_.jpg")
        self.assertEqual(sanitize_filename("  what?.jpeg.  "), "what_.jpeg")
        self.assertEqual(sanitize_filename("CON.jpg"), "_CON.jpg")
        self.assertEqual(sanitize_filename("NUL"), "_NUL")
        self.assertEqual(sanitize_filename("..", fallback="x"), "x")
        self.assertEqual(sanitize_filename("", fallback="fallback.jpg"), "fallback.jpg")
        long_name = sanitize_filename("a" * 300 + ".jpg")
        self.assertLessEqual(len(long_name), 150)
        self.assertTrue(long_name.endswith(".jpg"))

    def test_sanitize_album_name(self):
        self.assertEqual(sanitize_album_name("Trip: 2024 / Summer?"), "Trip_ 2024 _ Summer_")
        self.assertEqual(sanitize_album_name("CON"), "_CON")
        self.assertEqual(sanitize_album_name("  ...  "), "Album")
        self.assertEqual(sanitize_album_name(None, fallback="Album"), "Album")
        self.assertLessEqual(len(sanitize_album_name("x" * 200)), 80)

    def test_collision_helpers(self):
        self.assertEqual(split_collision_name("IMG_1.HEIC", 2), "IMG_1 (2).HEIC")
        used = {"img_1.jpg"}
        second = unique_component("IMG_1.jpg", used)
        self.assertEqual(second, "IMG_1 (2).jpg")
        used.add(second.casefold())
        self.assertEqual(unique_component("IMG_1.jpg", used), "IMG_1 (3).jpg")

    def test_content_disposition(self):
        self.assertEqual(filename_from_content_disposition('attachment; filename="a b.jpg"; size=1'), "a b.jpg")
        self.assertEqual(filename_from_content_disposition("attachment; filename*=UTF-8''caf%C3%A9.jpg"), "café.jpg")
        self.assertEqual(filename_from_content_disposition("attachment; filename=plain.mov"), "plain.mov")
        self.assertIsNone(filename_from_content_disposition(None))

    def test_capture_datetime_uses_tz_then_upload_then_epoch(self):
        taken = int(datetime(2024, 1, 1, 2, 0, tzinfo=timezone.utc).timestamp() * 1000)
        when, source = capture_datetime(taken, -5 * 3600 * 1000, None)
        self.assertEqual(source, "taken")
        self.assertEqual((when.year, when.month, when.day, when.hour), (2023, 12, 31, 21))
        upload = int(datetime(2025, 2, 3, 4, 0, tzinfo=timezone.utc).timestamp() * 1000)
        when, source = capture_datetime(None, 0, upload)
        self.assertEqual(source, "upload")
        self.assertEqual((when.year, when.month, when.day), (2025, 2, 3))
        when, source = capture_datetime(None, None, None)
        self.assertEqual(source, "unknown")
        self.assertEqual((when.year, when.month), (1970, 1))

    def test_extension_and_wiz_parser(self):
        self.assertEqual(extension_for_content_type("image/jpeg; charset=binary"), ".jpg")
        self.assertEqual(extension_for_content_type("video/quicktime"), ".mov")
        self.assertEqual(extension_for_content_type("application/octet-stream"), ".bin")
        html = '<html><script data-id="_gd">window.WIZ_global_data = {"SNlM0e":"tok","FdrFJe":"1"};</script></html>'
        self.assertEqual(parse_wiz_global_data(html)["SNlM0e"], "tok")
        with self.assertRaises(ValueError):
            parse_wiz_global_data("<html>no data</html>")


if __name__ == "__main__":
    unittest.main()
