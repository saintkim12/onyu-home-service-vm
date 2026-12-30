import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

from upiece_watch import listing, store
from upiece_watch.store import StateError


def song(song_id, parts, title="곡"):
    return {
        "id": song_id,
        "title": title,
        "artist": "가수",
        "album": "앨범",
        "parts": parts,
        "url": listing.ITEM_URL.format(song_id),
    }


class StoreFileTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="uw-store-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.path = os.path.join(self.dir, "state.json")

    def write_raw(self, data):
        with open(self.path, "wb") as f:
            f.write(data)

    def read_raw(self):
        with open(self.path, "rb") as f:
            return f.read()

    def test_missing_file_is_a_first_run(self):
        self.assertIsNone(store.load(self.path))

    def test_round_trip_keeps_pending_body_bytes(self):
        entry = store.new_entry("12월 5째 주", store.new_items({}, [song("1", ["2"])]))
        state = {"schema": 1, "week": "12월 5째 주", "songs": store.saved_songs([song("1", ["2"])]), "pending": [entry]}
        store.save(self.path, state)
        loaded = store.load(self.path)
        self.assertEqual(loaded, state)
        self.assertEqual(loaded["pending"][0]["body"].encode("utf-8"), entry["body"].encode("utf-8"))

    def test_corrupt_file_is_refused_and_not_touched(self):
        data = b'{"schema": 1, "week": '
        self.write_raw(data)
        with self.assertRaises(StateError):
            store.load(self.path)
        self.assertEqual(self.read_raw(), data)

    def test_unexpected_structure_is_refused(self):
        self.write_raw(json.dumps({"songs": []}).encode("utf-8"))
        with self.assertRaises(StateError):
            store.load(self.path)

    def test_pending_body_that_is_not_json_is_refused(self):
        state = {"schema": 1, "week": "", "songs": {}, "pending": [
            {"delivery_id": "x", "count": 1, "body": "not json"}]}
        self.write_raw(json.dumps(state).encode("utf-8"))
        with self.assertRaises(StateError):
            store.load(self.path)

    def test_failed_replace_keeps_the_old_file(self):
        old = {"schema": 1, "week": "a", "songs": {}, "pending": []}
        new = {"schema": 1, "week": "b", "songs": {}, "pending": []}
        store.save(self.path, old)
        before = self.read_raw()
        with mock.patch("upiece_watch.store.os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                store.save(self.path, new)
        self.assertEqual(self.read_raw(), before)


class ChangeTest(unittest.TestCase):
    def test_new_gained_unchanged_and_removed(self):
        saved = store.saved_songs([song("1", ["2"]), song("2", ["3"]), song("3", ["3"])])
        now = [song("1", ["2", "3"]), song("2", ["3"]), song("4", ["6"])]
        items = store.new_items(saved, now)
        self.assertEqual([item["id"] for item in items], ["1", "4"])
        self.assertEqual(items[0]["parts"], ["피아노", "멜로디"])
        self.assertEqual(items[1]["parts"], ["기타"])

    def test_week_only_change_has_no_items(self):
        saved = store.saved_songs([song("1", ["2"])])
        self.assertEqual(store.new_items(saved, [song("1", ["2"])]), [])

    def test_unknown_part_is_kept_visible(self):
        items = store.new_items({}, [song("1", ["7"])])
        self.assertEqual(items[0]["parts"], ["미확인 파트(7)"])

    def test_each_change_gets_its_own_id_and_body(self):
        items = store.new_items({}, [song("1", ["2"])])
        first = store.new_entry("12월 5째 주", items)
        second = store.new_entry("12월 5째 주", items)
        self.assertNotEqual(first["delivery_id"], second["delivery_id"])
        self.assertNotEqual(first["body"], second["body"])

    def test_body_is_the_documented_payload(self):
        entry = store.new_entry("12월 5째 주", store.new_items({}, [song("1", ["3"], title="제목")]))
        body = json.loads(entry["body"])
        self.assertEqual(set(body), {"event", "delivery_id", "week", "items"})
        self.assertEqual(body["event"], "list_changed")
        self.assertEqual(body["delivery_id"], entry["delivery_id"])
        self.assertEqual(body["items"][0]["title"], "제목")
        self.assertEqual(body["items"][0]["parts"], ["멜로디"])
        self.assertEqual(entry["count"], 1)


if __name__ == "__main__":
    unittest.main()
