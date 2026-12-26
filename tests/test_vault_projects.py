import os
import shutil
import tempfile
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from luna import vault_service
from luna.app import app, jobs


class TestVaultProjects(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.env_patch = patch.dict(os.environ, {"MEDIA_STORAGE_DIR": self.test_dir})
        self.env_patch.start()
        self.client = TestClient(app)

    def tearDown(self):
        self.env_patch.stop()
        if os.path.exists(self.test_dir):
            shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_get_vault_projects_empty(self):
        """GET /api/vault/projects returns empty project list and next index 1."""
        response = self.client.get("/api/vault/projects")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn("projects", data)
        self.assertIn("stats", data)
        self.assertIn("next_workspace_index", data)
        self.assertEqual(data["projects"], [])
        self.assertEqual(data["next_workspace_index"], 1)

    def test_save_and_list_projects(self):
        """Create project with files and verify retrieval via API."""
        ws_dir = os.path.join(self.test_dir, "01-AI-Clips", "Workspace 01")
        os.makedirs(ws_dir, exist_ok=True)
        file_path = os.path.join(ws_dir, "clip_1.mp4")
        with open(file_path, "wb") as f:
            f.write(b"0" * 2048)

        project_data = {
            "project_id": "proj_test_01",
            "workspace_name": "Workspace 01",
            "platform": "youtube",
            "action": "type_yt_ai_clip",
            "source_title": "Podcast Episode 1",
            "created_at": time.time(),
            "folder_path": ws_dir,
            "files": [
                {
                    "id": "f_01",
                    "title": "Clip 1",
                    "filename": "clip_1.mp4",
                    "file_path": file_path,
                    "url": "/media-vault/01-AI-Clips/Workspace 01/clip_1.mp4",
                    "file_size": 2048,
                    "type": "video",
                }
            ],
        }
        vault_service.save_project_metadata(ws_dir, project_data)

        response = self.client.get("/api/vault/projects")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(len(data["projects"]), 1)
        self.assertEqual(data["projects"][0]["workspace_name"], "Workspace 01")
        self.assertEqual(data["projects"][0]["source_title"], "Podcast Episode 1")
        self.assertEqual(len(data["projects"][0]["files"]), 1)
        self.assertEqual(data["next_workspace_index"], 2)

    def test_rename_project(self):
        """PATCH /api/vault/project/{id}/rename should update workspace_name."""
        ws_dir = os.path.join(self.test_dir, "02-YouTube-Full", "Workspace 01")
        os.makedirs(ws_dir, exist_ok=True)
        project_data = {
            "project_id": "proj_rename_1",
            "workspace_name": "Workspace 01",
            "platform": "youtube",
            "action": "type_yt_video",
            "source_title": "Original Title",
            "created_at": time.time(),
            "folder_path": ws_dir,
            "files": [],
        }
        vault_service.save_project_metadata(ws_dir, project_data)

        rename_resp = self.client.patch(
            "/api/vault/project/proj_rename_1/rename",
            json={"new_name": "My Edited Workspace"},
        )
        self.assertEqual(rename_resp.status_code, 200)
        self.assertEqual(rename_resp.json()["status"], "renamed")

        # Verify updated name via GET
        get_resp = self.client.get("/api/vault/projects")
        projects = get_resp.json()["projects"]
        self.assertEqual(len(projects), 1)
        self.assertEqual(projects[0]["workspace_name"], "My Edited Workspace")

    def test_rename_legacy_project_virtual_id(self):
        """PATCH /api/vault/project/{id}/rename should succeed for legacy folders without project_id."""
        legacy_dir = os.path.join(self.test_dir, "01-AI-Clips", "2026-09-07_Rahasia-Sukses-Miliarder-Podcast")
        os.makedirs(legacy_dir, exist_ok=True)
        clip_file = os.path.join(legacy_dir, "clip_01.mp4")
        with open(clip_file, "wb") as f:
            f.write(b"0" * 1024)

        # Legacy flat metadata without project_id
        import json
        with open(os.path.join(legacy_dir, "meta.json"), "w", encoding="utf-8") as f:
            json.dump([
                {
                    "id": "clip_01",
                    "title": "Podcast Clip",
                    "platform": "youtube",
                    "action": "youtube_ai_clip",
                    "file_path": clip_file,
                    "saved_at": time.time(),
                }
            ], f)

        # Rename using the deterministic virtual ID the API hands out for this folder.
        virtual_id = vault_service._generate_folder_project_id(legacy_dir)
        rename_resp = self.client.patch(
            f"/api/vault/project/{virtual_id}/rename",
            json={"new_name": "Project 1"},
        )
        self.assertEqual(rename_resp.status_code, 200)
        self.assertEqual(rename_resp.json()["status"], "renamed")

        # Verify updated name
        get_resp = self.client.get("/api/vault/projects")
        projects = get_resp.json()["projects"]
        self.assertEqual(len(projects), 1)
        self.assertEqual(projects[0]["workspace_name"], "Project 1")


    def test_delete_project(self):
        """DELETE /api/vault/project/{id} should remove project and files."""
        ws_dir = os.path.join(self.test_dir, "03-Instagram-Reels", "Workspace 01")
        os.makedirs(ws_dir, exist_ok=True)
        vid_file = os.path.join(ws_dir, "reels.mp4")
        with open(vid_file, "wb") as f:
            f.write(b"0" * 1024)

        project_data = {
            "project_id": "proj_del_1",
            "workspace_name": "Workspace 01",
            "platform": "instagram",
            "action": "type_ig_reels",
            "source_title": "Reels Video",
            "created_at": time.time(),
            "folder_path": ws_dir,
            "files": [
                {
                    "id": "f_reels_1",
                    "title": "Reels Video",
                    "filename": "reels.mp4",
                    "file_path": vid_file,
                    "url": "/media-vault/03-Instagram-Reels/Workspace 01/reels.mp4",
                    "file_size": 1024,
                    "type": "video",
                }
            ],
        }
        vault_service.save_project_metadata(ws_dir, project_data)

        del_resp = self.client.delete("/api/vault/project/proj_del_1")
        self.assertEqual(del_resp.status_code, 200)
        self.assertEqual(del_resp.json()["status"], "deleted")
        self.assertFalse(os.path.exists(vid_file))

        get_resp = self.client.get("/api/vault/projects")
        self.assertEqual(len(get_resp.json()["projects"]), 0)

    def test_cancel_job(self):
        """POST /api/cancel/{job_id} should set status to cancelled."""
        job_id = "test_cancel_123"
        jobs[job_id] = {
            "id": job_id,
            "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "action": "type_yt_ai_clip",
            "workspace_name": "Workspace 01",
            "status": "processing",
            "stage": "downloading",
            "cancelled": False,
            "logs": [],
            "results": [],
            "error": None,
        }

        cancel_resp = self.client.post(f"/api/cancel/{job_id}")
        self.assertEqual(cancel_resp.status_code, 200)
        self.assertEqual(cancel_resp.json()["status"], "cancelled")
        self.assertTrue(jobs[job_id]["cancelled"])
        self.assertEqual(jobs[job_id]["status"], "cancelled")

    def test_process_request_accepts_workspace_name(self):
        """POST /api/process accepts custom workspace_name."""
        payload = {
            "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "action": "type_yt_video",
            "workspace_name": "Workspace Keren",
            "quality": "1080",
        }
        with patch("luna.app._worker_process"):
            resp = self.client.post("/api/process", json=payload)
            self.assertEqual(resp.status_code, 200)
            data = resp.json()
            job_id = data.get("job_id")
            self.assertIn(job_id, jobs)
            self.assertEqual(jobs[job_id]["workspace_name"], "Workspace Keren")

    def test_merge_into_existing_workspace_same_type(self):
        """_save_project_to_vault merges files into an existing workspace when types match."""
        from luna.app import _save_project_to_vault

        src_file1 = os.path.join(self.test_dir, "test1.mp4")
        with open(src_file1, "wb") as f:
            f.write(b"video data 1")

        proj1 = _save_project_to_vault(
            workspace_name="YouTube Collection",
            action="type_yt_video",
            platform="youtube",
            source_title="Video 1",
            files_to_save=[{
                "file_path": src_file1,
                "title": "Video 1",
                "type": "video",
            }]
        )
        self.assertIsNotNone(proj1)
        self.assertEqual(len(proj1["files"]), 1)
        orig_proj_id = proj1["project_id"]

        # Add a second YouTube Full Video using the same workspace name with different casing.
        src_file2 = os.path.join(self.test_dir, "test2.mp4")
        with open(src_file2, "wb") as f:
            f.write(b"video data 2")

        proj2 = _save_project_to_vault(
            workspace_name="YOUTUBE COLLECTION",
            action="type_yt_video",
            platform="youtube",
            source_title="Video 2",
            files_to_save=[{
                "file_path": src_file2,
                "title": "Video 2",
                "type": "video",
            }]
        )
        self.assertIsNotNone(proj2)
        self.assertEqual(proj2["project_id"], orig_proj_id)
        self.assertEqual(len(proj2["files"]), 2)

        api_resp = self.client.get("/api/vault/projects")
        self.assertEqual(api_resp.status_code, 200)
        projects = api_resp.json()["projects"]
        self.assertEqual(len(projects), 1)
        self.assertEqual(len(projects[0]["files"]), 2)

    def test_concurrent_merge_into_existing_workspace_preserves_all_files(self):
        """Concurrent _save_project_to_vault merges must not lose files in meta.json."""
        import json
        import threading
        import time
        from unittest.mock import patch
        from luna import vault_service
        from luna.app import _save_project_to_vault

        seed_src = os.path.join(self.test_dir, "seed.mp4")
        with open(seed_src, "wb") as f:
            f.write(b"seed")

        seeded = _save_project_to_vault(
            workspace_name="Concurrent Merge WS",
            action="type_yt_video",
            platform="youtube",
            source_title="Seed Video",
            files_to_save=[{"file_path": seed_src, "title": "Seed", "type": "video"}],
        )
        self.assertIsNotNone(seeded)
        meta_path = os.path.join(seeded["folder_path"], vault_service.INDEX_FILE_NAME)

        sources = []
        for idx in range(4):
            src = os.path.join(self.test_dir, f"vid_{idx}.mp4")
            with open(src, "wb") as f:
                f.write(f"video data {idx}".encode("utf-8"))
            sources.append(src)

        orig_write = vault_service._atomic_write_json
        errors = []

        def slow_write(path, data):
            time.sleep(0.015)
            orig_write(path, data)

        def merge_worker(idx, src_path):
            try:
                _save_project_to_vault(
                    workspace_name="Concurrent Merge WS",
                    action="type_yt_video",
                    platform="youtube",
                    source_title=f"Video {idx}",
                    files_to_save=[{"file_path": src_path, "title": f"Video {idx}", "type": "video"}],
                )
            except Exception as exc:
                errors.append(exc)

        with patch.object(vault_service, "_atomic_write_json", side_effect=slow_write):
            threads = [
                threading.Thread(target=merge_worker, args=(i, src))
                for i, src in enumerate(sources)
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10)

        self.assertEqual(errors, [])
        with open(meta_path, "r", encoding="utf-8") as f:
            saved = json.load(f)
        self.assertEqual(len(saved), 1)
        filenames = {entry["filename"] for entry in saved[0]["files"]}
        self.assertEqual(filenames, {"seed.mp4", *(f"vid_{i}.mp4" for i in range(4))})

    def test_rejects_cross_type_workspace_merge_and_ai_clipper_existing(self):
        """Both /api/process and _save_project_to_vault must block cross-type merges and AI Clipper reuse."""
        from luna.app import _save_project_to_vault

        mp3_file = os.path.join(self.test_dir, "song.mp3")
        with open(mp3_file, "wb") as f:
            f.write(b"audio bytes")
        _save_project_to_vault(
            workspace_name="Youtube Music",
            action="type_yt_mp3",
            platform="youtube",
            source_title="Song 1",
            files_to_save=[{"file_path": mp3_file, "title": "Song 1", "type": "audio"}],
        )

        clip_file = os.path.join(self.test_dir, "short_01.mp4")
        with open(clip_file, "wb") as f:
            f.write(b"ai clip bytes")
        _save_project_to_vault(
            workspace_name="Podcast AI Clips",
            action="type_yt_ai_clip",
            platform="youtube",
            source_title="Podcast 1",
            files_to_save=[{"file_path": clip_file, "title": "Clip 1", "type": "video"}],
        )

        vid_file = os.path.join(self.test_dir, "full.mp4")
        with open(vid_file, "wb") as f:
            f.write(b"full video bytes")

        # 1) Direct save: Full Video into Audio MP3 workspace -> blocked
        with self.assertRaises(ValueError):
            _save_project_to_vault(
                workspace_name="Youtube Music",
                action="type_yt_video",
                platform="youtube",
                source_title="Wrong Type",
                files_to_save=[{"file_path": vid_file, "title": "Full", "type": "video"}],
            )

        # 2) Direct save: AI Clipper into an existing workspace name -> blocked
        with self.assertRaises(ValueError):
            _save_project_to_vault(
                workspace_name="Podcast AI Clips",
                action="type_yt_ai_clip",
                platform="youtube",
                source_title="Podcast 2",
                files_to_save=[{"file_path": vid_file, "title": "Clip 2", "type": "video"}],
            )

        # 3) API /api/process: Full Video into Audio MP3 workspace -> HTTP 400
        with patch("luna.app._worker_process"):
            r1 = self.client.post("/api/process", json={
                "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                "action": "type_yt_video",
                "workspace_name": "Youtube Music",
                "workspace_mode": "existing",
            })
            self.assertEqual(r1.status_code, 400)
            self.assertIn("Audio MP3", r1.json()["detail"])

            # 4) API /api/process: Video Trimmer into Audio MP3 workspace -> HTTP 400
            r2 = self.client.post("/api/process", json={
                "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                "action": "type_yt_clip",
                "workspace_name": "Youtube Music",
                "start_time": "00:00",
                "end_time": "00:10",
            })
            self.assertEqual(r2.status_code, 400)

            # 5) API /api/process: Full Video into AI Clipper workspace -> HTTP 400
            r3 = self.client.post("/api/process", json={
                "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                "action": "type_yt_video",
                "workspace_name": "Podcast AI Clips",
            })
            self.assertEqual(r3.status_code, 400)
            self.assertIn("AI Clipper", r3.json()["detail"])

            # 6) API /api/process: AI Clipper with existing mode or duplicate name -> HTTP 400
            with patch("luna.app._missing_ai_clip_api_keys", return_value=None):
                r4 = self.client.post("/api/process", json={
                    "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                    "action": "type_yt_ai_clip",
                    "workspace_name": "Podcast AI Clips",
                    "workspace_mode": "new",
                })
                self.assertEqual(r4.status_code, 400)
                self.assertIn("AI Clipper", r4.json()["detail"])

                r5 = self.client.post("/api/process", json={
                    "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                    "action": "type_yt_ai_clip",
                    "workspace_name": "Brand New Clips",
                    "workspace_mode": "existing",
                })
                self.assertEqual(r5.status_code, 400)
                self.assertIn("AI Clipper", r5.json()["detail"])

            # 7) API /api/process: Audio MP3 into existing Audio MP3 workspace -> HTTP 200
            r6 = self.client.post("/api/process", json={
                "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                "action": "type_yt_mp3",
                "workspace_name": "Youtube Music",
                "workspace_mode": "existing",
            })
            self.assertEqual(r6.status_code, 200)


if __name__ == "__main__":
    unittest.main()

