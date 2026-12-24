"""Regression tests for the high-priority defects found in the platform audit."""
import hashlib
import inspect
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from fastapi import HTTPException
from fastapi.testclient import TestClient

import cloud_store
import main

MP3 = Path(__file__).with_name("test_1s.mp3").read_bytes()
GUEST = cloud_store.Identity(id="user-1", email=None, is_anonymous=True, token="t")


def _identity_or_401(request):
    if not request.headers.get("authorization"):
        raise HTTPException(status_code=401, detail="Sign in or start a guest session first.")
    return GUEST


class BaseCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.music = self.root / "music"
        self.music.mkdir()
        self.patch(main, "MUSIC_DIR", self.music)
        self.client = TestClient(main.app)

    def patch(self, target, name, value):
        patcher = mock.patch.object(target, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def cloud(self):
        self.patch(main, "IS_CLOUD", True)
        self.patch(cloud_store, "ENABLED", True)
        self.patch(cloud_store, "identity", _identity_or_401)


class ServerStaysResponsive(BaseCase):
    def test_blocking_endpoints_run_in_worker_threads(self):
        blocking = {"/transcribe", "/list_lrc", "/save_modified", "/save_lrc", "/upload_audio",
                    "/api/usage", "/api/tag/upload", "/search_metadata", "/fetch_youtube_meta"}
        seen = set()
        for route in main.app.routes:
            if getattr(route, "path", None) in blocking:
                seen.add(route.path)
                self.assertFalse(inspect.iscoroutinefunction(route.endpoint), route.path)
        self.assertEqual(seen, blocking)

    def test_health_answers_while_a_transcription_is_running(self):
        started = threading.Event()

        def slow_transcription(_path):
            started.set()
            time.sleep(1.5)
            return [{"start": 0.0, "text": "hello"}]

        self.patch(main, "transcribe_audio", slow_transcription)
        result = {}
        worker = threading.Thread(target=lambda: result.update(response=TestClient(main.app).post(
            "/transcribe", files={"audio_file": ("song.mp3", MP3, "audio/mpeg")})))
        worker.start()
        self.assertTrue(started.wait(5))
        began = time.monotonic()
        self.assertEqual(self.client.get("/health").status_code, 200)
        self.assertLess(time.monotonic() - began, 1.0)
        worker.join()
        self.assertEqual(result["response"].status_code, 200)
        self.assertTrue((self.music / "song.lrc").exists())


class CloudEndpointsNeedASession(BaseCase):
    def setUp(self):
        super().setUp()
        self.cloud()

    def test_upload_and_lookup_endpoints_reject_anonymous_callers(self):
        files = {"audio_file": ("song.mp3", MP3, "audio/mpeg")}
        self.assertEqual(self.client.post("/upload_audio", files=files).status_code, 401)
        self.assertEqual(self.client.get("/search_metadata", params={"q": "x"}).status_code, 401)
        self.assertEqual(self.client.post("/fetch_youtube_meta",
                                          data={"url": "https://example.com/v"}).status_code, 401)

    def test_upload_works_with_a_session_and_enforces_the_size_limit(self):
        auth = {"Authorization": "Bearer t"}
        files = {"audio_file": ("song.mp3", MP3, "audio/mpeg")}
        ok = self.client.post("/upload_audio", files=files, headers=auth)
        self.assertEqual(ok.status_code, 200)
        self.assertIn("token", ok.json())
        Path(main._audio_tokens.pop(ok.json()["token"])["path"]).unlink()
        self.patch(main, "MAX_UPLOAD_BYTES", 100)
        before = set(Path(tempfile.gettempdir()).glob("*.mp3"))
        self.assertEqual(self.client.post("/upload_audio", files=files, headers=auth).status_code, 413)
        self.assertEqual(set(Path(tempfile.gettempdir()).glob("*.mp3")), before)

    def test_desktop_folder_endpoints_do_not_exist_in_the_cloud(self):
        (self.music / "a.mp3").write_bytes(MP3)
        self.assertEqual(self.client.get("/list_mp3").json(), {"files": []})
        self.assertEqual(self.client.get("/list_all_mp3").json(), {"files": []})
        self.assertEqual(self.client.get("/get_tags/a.mp3").status_code, 404)
        self.assertEqual(self.client.get("/stream_local_audio/a.mp3").status_code, 404)
        self.assertEqual(self.client.post("/update_tags", data={"filename": "a.mp3"}).status_code, 404)
        self.assertEqual(self.client.post(
            "/rename_mp3", data={"filename": "a.mp3", "new_name": "b.mp3"}).status_code, 404)
        self.assertTrue((self.music / "a.mp3").exists())


class GuestNetworkLimitUsesVisitorAddress(BaseCase):
    @staticmethod
    def request(headers, peer="10.0.0.5"):
        return SimpleNamespace(headers=headers, client=SimpleNamespace(host=peer))

    def test_cloud_reads_the_address_reported_by_the_proxy(self):
        self.patch(main, "IS_CLOUD", True)
        self.assertEqual(main._client_ip(self.request(
            {"x-forwarded-for": "203.0.113.7, 10.0.0.5"})), "203.0.113.7")
        self.assertEqual(main._client_ip(self.request(
            {"cf-connecting-ip": "198.51.100.9", "x-forwarded-for": "1.1.1.1"})), "198.51.100.9")
        self.assertEqual(main._client_ip(self.request({})), "10.0.0.5")

    def test_local_ignores_forwarding_headers(self):
        self.assertEqual(main._client_ip(self.request(
            {"x-forwarded-for": "203.0.113.7"}, peer="127.0.0.1")), "127.0.0.1")

    def test_two_visitors_behind_the_proxy_get_different_limit_keys(self):
        self.cloud()
        self.patch(main, "_probe_duration", lambda _path: 1)
        self.patch(main, "transcribe_audio", lambda _path: [])
        self.patch(cloud_store, "save_lrc", lambda *a, **k: {"id": "r"})
        keys = []
        self.patch(cloud_store, "reserve_transcription",
                   lambda who, seconds, key, release_hash=None: keys.append(key) or {})
        for address in ("203.0.113.7", "203.0.113.8"):
            response = self.client.post(
                "/transcribe", files={"audio_file": ("song.mp3", MP3, "audio/mpeg")},
                headers={"Authorization": "Bearer t", "X-Forwarded-For": address})
            self.assertEqual(response.status_code, 200)
        self.assertNotEqual(keys[0], keys[1])


class FailedTranscriptionIsRefunded(BaseCase):
    def setUp(self):
        super().setUp()
        self.cloud()
        self.patch(main, "_probe_duration", lambda _path: 1)
        self.reserved, self.released = [], []
        self.patch(cloud_store, "reserve_transcription",
                   lambda who, seconds, key, release_hash=None:
                   self.reserved.append(release_hash) or
                   {"used": 1, "limit": 3, "remaining": 2, "usage_id": "usage-1"})
        self.patch(cloud_store, "release_transcription",
                   lambda who, usage_id, nonce: self.released.append((usage_id, nonce)))
        self.patch(cloud_store, "save_lrc", lambda *a, **k: {"id": "record-1"})

    def post(self):
        return self.client.post("/transcribe", headers={"Authorization": "Bearer t"},
                                files={"audio_file": ("song.mp3", MP3, "audio/mpeg")})

    def test_failure_releases_the_reservation_with_the_matching_nonce(self):
        def fail(_path):
            raise HTTPException(status_code=500, detail="Groq transcription failed")
        self.patch(main, "transcribe_audio", fail)
        self.assertEqual(self.post().status_code, 500)
        self.assertEqual(len(self.released), 1)
        usage_id, nonce = self.released[0]
        self.assertEqual(usage_id, "usage-1")
        self.assertEqual(hashlib.sha256(nonce.encode()).hexdigest(), self.reserved[0])

    def test_success_keeps_the_reservation_and_hides_its_id(self):
        self.patch(main, "transcribe_audio", lambda _path: [{"start": 0.0, "text": "hi"}])
        response = self.post()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.released, [])
        self.assertEqual(response.json()["usage"], {"used": 1, "limit": 3, "remaining": 2})

    def test_reserve_falls_back_when_database_lacks_the_new_function(self):
        calls = []

        def fake_request(path, token, method="GET", body=None, headers=None):
            calls.append(body)
            if "p_release_hash" in body:
                raise HTTPException(status_code=400, detail=(
                    "Could not find the function public.reserve_transcription"))
            return {"used": 1}
        mock.patch.stopall()
        with mock.patch.object(cloud_store, "_request", fake_request):
            self.assertEqual(cloud_store.reserve_transcription(GUEST, 5, "k", "h"), {"used": 1})
        self.assertEqual(len(calls), 2)
        self.assertNotIn("p_release_hash", calls[1])


class LocalFilenamesStayInsideMusicFolder(BaseCase):
    def setUp(self):
        super().setUp()
        self.outside = self.root / "outside.lrc"
        self.outside.write_text("[00:01.00] secret line\n", encoding="utf-8")
        (self.music / "song.lrc").write_text("[00:01.00] hello\n", encoding="utf-8")
        (self.music / "song_modified.lrc").write_text("[00:01.00] hello\n", encoding="utf-8")

    def test_reading_outside_the_folder_is_refused(self):
        for url in ("/get_lrc/..%5Coutside.lrc", "/get_lrc/..%5C..%5Coutside.lrc",
                    "/get_modified_lrc/..%5Coutside_modified.lrc"):
            self.assertEqual(self.client.get(url).status_code, 400, url)

    def test_save_modified_cannot_delete_a_file_outside_the_folder(self):
        for name in ("../outside.lrc", "..\\outside.lrc", str(self.outside)):
            response = self.client.post("/save_modified",
                                        data={"filename": name, "corrected_lyrics": "x"})
            self.assertEqual(response.status_code, 400, name)
        self.assertTrue(self.outside.exists())
        self.assertFalse((self.music / "outside_modified.lrc").exists())

    def test_normal_files_still_work(self):
        self.assertEqual(self.client.get("/get_lrc/song.lrc").json()["lines"][0]["text"], "hello")
        self.assertEqual(self.client.get("/get_modified_lrc/song_modified.lrc").status_code, 200)
        response = self.client.post("/save_modified",
                                    data={"filename": "song.lrc", "corrected_lyrics": "fixed"})
        self.assertEqual(response.json(), {"saved_as": "song_modified.lrc"})
        self.assertFalse((self.music / "song.lrc").exists())


if __name__ == "__main__":
    unittest.main()
