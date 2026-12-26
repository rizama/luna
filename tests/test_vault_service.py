import json
import os
import shutil
import tempfile
import time
import unittest
from unittest.mock import patch

from luna import vault_service


class TestVaultService(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.env_patch = patch.dict(os.environ, {"MEDIA_STORAGE_DIR": self.test_dir})
        self.env_patch.start()

    def tearDown(self):
        self.env_patch.stop()
        if os.path.exists(self.test_dir):
            shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_constants(self):
        """Verify INDEX_FILE_NAME is meta.json."""
        self.assertEqual(vault_service.INDEX_FILE_NAME, "meta.json")

    def test_save_media_metadata_sets_saved_at_and_creates_meta(self):
        """Verify save_media_metadata sets saved_at, creates meta.json, and returns item."""
        target_dir = os.path.join(self.test_dir, "02-YouTube-Full")
        item = {
            "id": "item_1",
            "title": "Video 1",
            "filename": "2026-09-07_Video 1.mp4",
            "file_path": os.path.join(target_dir, "2026-09-07_Video 1.mp4"),
        }
        before_time = time.time()
        result = vault_service.save_media_metadata(target_dir, item)
        after_time = time.time()

        self.assertEqual(result["id"], "item_1")
        self.assertIn("saved_at", result)
        self.assertGreaterEqual(result["saved_at"], before_time)
        self.assertLessEqual(result["saved_at"], after_time)

        meta_file = os.path.join(target_dir, "meta.json")
        self.assertTrue(os.path.exists(meta_file))
        with open(meta_file, "r", encoding="utf-8") as f:
            data = json.load(f)
        self.assertIsInstance(data, list)
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["id"], "item_1")

    def test_save_media_metadata_preserves_existing_saved_at(self):
        """Verify custom saved_at is preserved when already present."""
        target_dir = os.path.join(self.test_dir, "03-Instagram-Reels")
        custom_time = 1700000000.0
        item = {
            "id": "ig_1",
            "title": "Reel 1",
            "saved_at": custom_time,
        }
        result = vault_service.save_media_metadata(target_dir, item)
        self.assertEqual(result["saved_at"], custom_time)

    def test_save_media_metadata_updates_existing_item(self):
        """Verify saving an item with the same id updates it in place."""
        target_dir = os.path.join(self.test_dir, "04-TikTok-Clean")
        item1 = {"id": "tk_1", "title": "Old Title", "caption": "Old"}
        item2 = {"id": "tk_2", "title": "Other Video"}
        vault_service.save_media_metadata(target_dir, item1)
        vault_service.save_media_metadata(target_dir, item2)

        # Update item1
        item1_updated = {"id": "tk_1", "title": "New Title", "caption": "Updated"}
        vault_service.save_media_metadata(target_dir, item1_updated)

        meta_file = os.path.join(target_dir, "meta.json")
        with open(meta_file, "r", encoding="utf-8") as f:
            data = json.load(f)

        self.assertEqual(len(data), 2)
        titles = {i["id"]: i["title"] for i in data}
        self.assertEqual(titles["tk_1"], "New Title")
        self.assertEqual(titles["tk_2"], "Other Video")

    def test_save_media_metadata_resolves_relative_and_category(self):
        """Verify save_media_metadata resolves category names to category folder."""
        item = {"id": "yt_cat_1", "title": "Category Test"}
        vault_service.save_media_metadata("02-YouTube-Full", item)

        expected_meta = os.path.join(self.test_dir, "02-YouTube-Full", "meta.json")
        self.assertTrue(os.path.exists(expected_meta))

    def test_list_vault_items_empty(self):
        """Verify list_vault_items returns empty list when no items exist."""
        items = vault_service.list_vault_items()
        self.assertEqual(items, [])

    def test_list_vault_items_sorted_saved_at_desc(self):
        """Verify list_vault_items returns flat list sorted by saved_at descending."""
        cat1 = os.path.join(self.test_dir, "01-AI-Clips", "clip_folder")
        cat2 = os.path.join(self.test_dir, "05-Audio-MP3")

        item_old = {"id": "item_old", "title": "Old", "saved_at": 100.0}
        item_mid = {"id": "item_mid", "title": "Mid", "saved_at": 200.0}
        item_new = {"id": "item_new", "title": "New", "saved_at": 300.0}

        vault_service.save_media_metadata(cat1, item_old)
        vault_service.save_media_metadata(cat2, item_new)
        vault_service.save_media_metadata(cat1, item_mid)

        items = vault_service.list_vault_items()
        self.assertEqual(len(items), 3)
        self.assertEqual([i["id"] for i in items], ["item_new", "item_mid", "item_old"])

    def test_list_vault_items_handles_dict_meta_and_corrupted_json(self):
        """Verify list_vault_items handles dict-based meta.json and ignores invalid JSON."""
        dict_dir = os.path.join(self.test_dir, "Single-Item")
        os.makedirs(dict_dir, exist_ok=True)
        with open(os.path.join(dict_dir, "meta.json"), "w", encoding="utf-8") as f:
            json.dump({"id": "single_dict", "saved_at": 500.0}, f)

        corrupt_dir = os.path.join(self.test_dir, "Corrupted")
        os.makedirs(corrupt_dir, exist_ok=True)
        with open(os.path.join(corrupt_dir, "meta.json"), "w", encoding="utf-8") as f:
            f.write("{invalid-json-format")

        items = vault_service.list_vault_items()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["id"], "single_dict")

    def test_get_storage_stats(self):
        """Verify get_storage_stats calculates total files, bytes, mb, and gb correctly."""
        media_dir = os.path.join(self.test_dir, "02-YouTube-Full")
        os.makedirs(media_dir, exist_ok=True)

        # Create 1 MB file (1,048,576 bytes)
        file1 = os.path.join(media_dir, "video1.mp4")
        with open(file1, "wb") as f:
            f.write(b"0" * (1024 * 1024))

        # Create 2 MB file (2,097,152 bytes)
        file2 = os.path.join(media_dir, "video2.mp4")
        with open(file2, "wb") as f:
            f.write(b"0" * (2 * 1024 * 1024))

        # Create meta.json (should be excluded from media count & bytes)
        meta_file = os.path.join(media_dir, "meta.json")
        with open(meta_file, "w", encoding="utf-8") as f:
            f.write(json.dumps([{"id": "1"}, {"id": "2"}]))

        # Create hidden test file (should be excluded)
        hidden_file = os.path.join(media_dir, ".hidden_test")
        with open(hidden_file, "w", encoding="utf-8") as f:
            f.write("hidden")

        stats = vault_service.get_storage_stats()
        self.assertEqual(stats["storage_root"], os.path.abspath(self.test_dir))
        self.assertEqual(stats["total_files"], 2)
        self.assertEqual(stats["total_bytes"], 3 * 1024 * 1024)
        self.assertEqual(stats["total_mb"], 3.0)
        self.assertEqual(stats["total_gb"], 0.0)

    def test_delete_vault_item_removes_file_meta_and_empty_dir(self):
        """Verify delete_vault_item removes file, meta.json, and empty directory."""
        clip_dir = os.path.join(self.test_dir, "01-AI-Clips", "2026-09-07_TestClip")
        os.makedirs(clip_dir, exist_ok=True)
        media_file = os.path.join(clip_dir, "clip_01.mp4")
        with open(media_file, "wb") as f:
            f.write(b"dummy clip content")

        item = {
            "id": "clip_to_delete",
            "title": "Clip To Delete",
            "file_path": media_file,
        }
        vault_service.save_media_metadata(clip_dir, item)

        self.assertTrue(os.path.exists(media_file))
        self.assertTrue(os.path.exists(os.path.join(clip_dir, "meta.json")))
        self.assertTrue(os.path.exists(clip_dir))

        deleted = vault_service.delete_vault_item("clip_to_delete")
        self.assertTrue(deleted)
        self.assertFalse(os.path.exists(media_file))
        self.assertFalse(os.path.exists(os.path.join(clip_dir, "meta.json")))
        # Empty clip_dir should be removed
        self.assertFalse(os.path.exists(clip_dir))

    def test_delete_vault_item_with_remaining_items_preserves_dir(self):
        """Verify delete_vault_item updates meta.json when other items remain."""
        cat_dir = os.path.join(self.test_dir, "02-YouTube-Full")
        os.makedirs(cat_dir, exist_ok=True)

        file1 = os.path.join(cat_dir, "vid1.mp4")
        with open(file1, "wb") as f:
            f.write(b"vid1")

        file2 = os.path.join(cat_dir, "vid2.mp4")
        with open(file2, "wb") as f:
            f.write(b"vid2")

        vault_service.save_media_metadata(cat_dir, {"id": "del_1", "file_path": file1})
        vault_service.save_media_metadata(cat_dir, {"id": "keep_2", "file_path": file2})

        deleted = vault_service.delete_vault_item("del_1")
        self.assertTrue(deleted)
        self.assertFalse(os.path.exists(file1))
        self.assertTrue(os.path.exists(file2))
        self.assertTrue(os.path.exists(os.path.join(cat_dir, "meta.json")))

        items = vault_service.list_vault_items()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["id"], "keep_2")

    def test_delete_vault_item_not_found(self):
        """Verify delete_vault_item reports not_found when the id does not exist."""
        result = vault_service.delete_vault_item("non_existent_id")
        self.assertEqual(result, "not_found")

    def test_delete_vault_item_does_not_remove_file_outside_storage(self):
        outside_dir = tempfile.mkdtemp()
        try:
            outside_file = os.path.join(outside_dir, "keep.txt")
            with open(outside_file, "w", encoding="utf-8") as f:
                f.write("keep")

            item_dir = os.path.join(self.test_dir, "category")
            os.makedirs(item_dir)
            with open(os.path.join(item_dir, "meta.json"), "w", encoding="utf-8") as f:
                json.dump([{"id": "unsafe", "file_path": outside_file}], f)

            self.assertEqual(vault_service.delete_vault_item("unsafe"), "deleted")
            self.assertTrue(os.path.exists(outside_file))
        finally:
            shutil.rmtree(outside_dir, ignore_errors=True)

    def test_delete_vault_item_when_file_already_deleted(self):
        """Verify delete_vault_item succeeds even if physical file was already missing."""
        cat_dir = os.path.join(self.test_dir, "03-Instagram-Reels")
        missing_file = os.path.join(cat_dir, "already_gone.mp4")

        vault_service.save_media_metadata(cat_dir, {"id": "missing_file_item", "file_path": missing_file})

        deleted = vault_service.delete_vault_item("missing_file_item")
        self.assertTrue(deleted)
        self.assertEqual(vault_service.list_vault_items(), [])

    def test_rename_vault_item_preserves_extension_and_updates_project_metadata(self):
        """Renaming a file stem locks its extension even if user enters another dot suffix."""
        ws_dir = os.path.join(self.test_dir, "02-YouTube-Full", "Workspace_01")
        os.makedirs(ws_dir, exist_ok=True)
        orig_file = os.path.join(ws_dir, "Into You.mp3")
        with open(orig_file, "wb") as f:
            f.write(b"audio bytes")

        vault_service.save_project_metadata(ws_dir, {
            "project_id": "proj_abc123",
            "workspace_name": "Workspace 01",
            "files": [{
                "id": "file_audio_1",
                "title": "Into You.mp3",
                "filename": "Into You.mp3",
                "file_path": orig_file,
                "url": "/media-vault/02-YouTube-Full/Workspace_01/Into You.mp3",
            }],
        })

        # Trying a foreign extension keeps .mp3 locked at the end
        res1 = vault_service.rename_vault_item("file_audio_1", "Remix.wav")
        self.assertEqual(res1["status"], "renamed")
        self.assertEqual(res1["item"]["filename"], "Remix.wav.mp3")
        self.assertEqual(res1["item"]["title"], "Remix.wav.mp3")
        self.assertFalse(os.path.exists(orig_file))
        new_path_1 = os.path.join(ws_dir, "Remix.wav.mp3")
        self.assertTrue(os.path.exists(new_path_1))
        self.assertEqual(res1["item"]["file_path"], os.path.abspath(new_path_1))
        self.assertEqual(res1["item"]["url"], "/media-vault/02-YouTube-Full/Workspace_01/Remix.wav.mp3")

        # Passing the same extension avoids duplicating .mp3.mp3
        res2 = vault_service.rename_vault_item("file_audio_1", "Final Track.MP3")
        self.assertEqual(res2["status"], "renamed")
        self.assertEqual(res2["item"]["filename"], "Final Track.mp3")
        self.assertTrue(os.path.exists(os.path.join(ws_dir, "Final Track.mp3")))

    def test_rename_vault_item_conflict_invalid_and_locked(self):
        """Cover duplicate conflict, invalid names, missing id, and OS PermissionError."""
        ws_dir = os.path.join(self.test_dir, "02-YouTube-Full", "Workspace_02")
        os.makedirs(ws_dir, exist_ok=True)
        file1 = os.path.join(ws_dir, "Clip One.mp4")
        file2 = os.path.join(ws_dir, "Clip Two.mp4")
        with open(file1, "wb") as f:
            f.write(b"1")
        with open(file2, "wb") as f:
            f.write(b"2")

        vault_service.save_project_metadata(ws_dir, {
            "project_id": "proj_def456",
            "workspace_name": "Workspace 02",
            "files": [
                {"id": "f1", "title": "Clip One.mp4", "filename": "Clip One.mp4", "file_path": file1},
                {"id": "f2", "title": "Clip Two.mp4", "filename": "Clip Two.mp4", "file_path": file2},
            ],
        })

        self.assertEqual(vault_service.rename_vault_item("f1", "Clip Two")["status"], "conflict")
        self.assertEqual(vault_service.rename_vault_item("f1", ":::???")["status"], "invalid")
        self.assertEqual(vault_service.rename_vault_item("f1", ".mp4")["status"], "invalid")
        self.assertEqual(vault_service.rename_vault_item("nope", "Anything")["status"], "not_found")

        with patch("luna.vault_service.os.rename", side_effect=PermissionError("locked")), \
             patch("luna.vault_service.time.sleep"):
            res = vault_service.rename_vault_item("f1", "Blocked Rename")
        self.assertEqual(res["status"], "locked")
        # Metadata must remain unchanged when rename fails
        items = vault_service.list_vault_items()
        self.assertEqual([i["filename"] for i in items if i["id"] == "f1"], ["Clip One.mp4"])

    def test_rename_vault_item_title_only_preserves_disk_file_and_urls(self):
        """AI Clipper / Trimmer title-only rename updates display title without renaming file on disk."""
        ws_dir = os.path.join(self.test_dir, "01-AI-Clipper", "Clip_WS")
        os.makedirs(ws_dir, exist_ok=True)
        clip_file = os.path.join(ws_dir, "clip_01.mp4")
        with open(clip_file, "wb") as f:
            f.write(b"clip bytes")

        orig_url = "/media-vault/01-AI-Clipper/Clip_WS/clip_01.mp4"
        vault_service.save_project_metadata(ws_dir, {
            "project_id": "proj_clip_1",
            "workspace_name": "Clip Workspace",
            "files": [{
                "id": "clip_1",
                "title": "Old AI Hook",
                "filename": "clip_01.mp4",
                "file_path": clip_file,
                "url": orig_url,
            }],
        })

        res = vault_service.rename_vault_item("clip_1", "New Viral Hook?! (2026)", title_only=True)
        self.assertEqual(res["status"], "renamed")
        self.assertEqual(res["item"]["title"], "New Viral Hook?! (2026)")
        self.assertEqual(res["item"]["filename"], "clip_01.mp4")
        self.assertEqual(res["item"]["file_path"], clip_file)
        self.assertEqual(res["item"]["url"], orig_url)
        self.assertTrue(os.path.exists(clip_file))

        items = vault_service.list_vault_items()
        persisted = [i for i in items if i["id"] == "clip_1"][0]
        self.assertEqual(persisted["title"], "New Viral Hook?! (2026)")
        self.assertEqual(persisted["filename"], "clip_01.mp4")
        self.assertEqual(vault_service.rename_vault_item("clip_1", "   ", title_only=True)["status"], "invalid")

    def test_concurrent_save_project_metadata_preserves_all_projects(self):
        import threading
        import time

        ws_dir = os.path.join(self.test_dir, "01-AI-Short-Clips")
        vault_service.save_project_metadata(ws_dir, {"project_id": "proj_seed", "workspace_name": "Seed"})

        orig_write = vault_service._atomic_write_json
        counter_lock = threading.Lock()
        active_writers = 0
        max_active = 0
        errors = []

        def tracked_write(path, data):
            nonlocal active_writers, max_active
            with counter_lock:
                active_writers += 1
                if active_writers > max_active:
                    max_active = active_writers
            try:
                time.sleep(0.015)
                orig_write(path, data)
            finally:
                with counter_lock:
                    active_writers -= 1

        def worker(idx):
            try:
                vault_service.save_project_metadata(
                    ws_dir, {"project_id": f"proj_{idx}", "workspace_name": f"WS {idx}"}
                )
            except Exception as exc:
                errors.append(exc)

        with patch.object(vault_service, "_atomic_write_json", side_effect=tracked_write):
            threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10)

        self.assertEqual(errors, [])
        self.assertEqual(max_active, 1)
        with open(os.path.join(ws_dir, vault_service.INDEX_FILE_NAME), "r", encoding="utf-8") as f:
            saved = json.load(f)
        saved_ids = {entry["project_id"] for entry in saved}
        expected_ids = {"proj_seed", *(f"proj_{i}" for i in range(6))}
        self.assertEqual(saved_ids, expected_ids)

    def test_concurrent_save_media_and_rename_item_preserves_both(self):
        import threading
        import time

        ws_dir = os.path.join(self.test_dir, "02-YouTube-Full")
        os.makedirs(ws_dir, exist_ok=True)
        existing_file = os.path.join(ws_dir, "existing.mp4")
        with open(existing_file, "wb") as f:
            f.write(b"video bytes")

        vault_service.save_media_metadata(
            ws_dir,
            {
                "id": "item_existing",
                "title": "Original Title",
                "filename": "existing.mp4",
                "file_path": existing_file,
                "url": "/media-vault/02-YouTube-Full/existing.mp4",
            },
        )

        orig_write = vault_service._atomic_write_json
        errors = []

        def slow_write(path, data):
            time.sleep(0.015)
            orig_write(path, data)

        def do_rename():
            try:
                res = vault_service.rename_vault_item("item_existing", "Renamed Title", title_only=True)
                self.assertEqual(res["status"], "renamed")
            except Exception as exc:
                errors.append(exc)

        def do_save(idx):
            try:
                vault_service.save_media_metadata(
                    ws_dir,
                    {
                        "id": f"item_new_{idx}",
                        "title": f"New {idx}",
                        "filename": f"new_{idx}.mp4",
                        "file_path": os.path.join(ws_dir, f"new_{idx}.mp4"),
                    },
                )
            except Exception as exc:
                errors.append(exc)

        with patch.object(vault_service, "_atomic_write_json", side_effect=slow_write):
            threads = [threading.Thread(target=do_rename)]
            threads.extend(threading.Thread(target=do_save, args=(i,)) for i in range(4))
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10)

        self.assertEqual(errors, [])
        with open(os.path.join(ws_dir, vault_service.INDEX_FILE_NAME), "r", encoding="utf-8") as f:
            saved = json.load(f)
        by_id = {entry["id"]: entry for entry in saved}
        self.assertEqual(set(by_id.keys()), {"item_existing", *(f"item_new_{i}" for i in range(4))})
        self.assertEqual(by_id["item_existing"]["title"], "Renamed Title")

    def test_studio_and_vault_share_reentrant_folder_lock(self):
        import threading
        import time
        from luna import studio_service

        ws_dir = os.path.join(self.test_dir, "01-AI-Clipper", "Shared_Lock_WS")
        os.makedirs(ws_dir, exist_ok=True)
        self.assertIs(
            studio_service._get_workspace_folder_lock(ws_dir),
            vault_service.get_folder_lock(os.path.join(ws_dir, ".")),
        )

        # Fallback path: meta.json missing, so _append_workspace_file_record calls
        # vault_service.save_project_metadata while already holding the folder lock.
        fallback_proj = {
            "project_id": "proj_fallback",
            "workspace_name": "Fallback WS",
            "folder_path": ws_dir,
            "files": [],
        }
        fallback_errors = []

        def run_fallback():
            try:
                studio_service._append_workspace_file_record(
                    ws_dir,
                    "proj_fallback",
                    fallback_proj,
                    {"id": "f_fb", "filename": "edited_fb.mp4"},
                )
            except Exception as exc:
                fallback_errors.append(exc)

        fb_thread = threading.Thread(target=run_fallback)
        fb_thread.start()
        fb_thread.join(timeout=5)
        self.assertFalse(fb_thread.is_alive(), "Reentrant fallback path deadlocked")
        self.assertEqual(fallback_errors, [])

        with open(os.path.join(ws_dir, vault_service.INDEX_FILE_NAME), "r", encoding="utf-8") as f:
            fb_saved = json.load(f)
        self.assertEqual([f["id"] for f in fb_saved[0]["files"]], ["f_fb"])

        # Concurrent rename_vault_project + _append_workspace_file_record must preserve both updates.
        orig_write = vault_service._atomic_write_json
        race_errors = []

        def slow_write(path, data):
            time.sleep(0.015)
            orig_write(path, data)

        def do_append():
            try:
                studio_service._append_workspace_file_record(
                    ws_dir,
                    "proj_fallback",
                    fallback_proj,
                    {"id": "f_edited", "filename": "edited_2.mp4"},
                )
            except Exception as exc:
                race_errors.append(exc)

        def do_rename():
            try:
                self.assertTrue(vault_service.rename_vault_project("proj_fallback", "Renamed WS"))
            except Exception as exc:
                race_errors.append(exc)

        with patch.object(vault_service, "_atomic_write_json", side_effect=slow_write):
            t1 = threading.Thread(target=do_append)
            t2 = threading.Thread(target=do_rename)
            t1.start()
            t2.start()
            t1.join(timeout=10)
            t2.join(timeout=10)

        self.assertEqual(race_errors, [])
        with open(os.path.join(ws_dir, vault_service.INDEX_FILE_NAME), "r", encoding="utf-8") as f:
            final_saved = json.load(f)
        proj = final_saved[0]
        self.assertEqual(proj["workspace_name"], "Renamed WS")
        self.assertEqual({f["id"] for f in proj["files"]}, {"f_fb", "f_edited"})


if __name__ == "__main__":
    unittest.main()
