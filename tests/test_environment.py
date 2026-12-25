import importlib
import os
import tempfile
import unittest
from unittest import mock

from fastapi.testclient import TestClient

import main


class EnvironmentTests(unittest.TestCase):
    def reload(self, **env):
        clean = {k: v for k, v in os.environ.items()
                 if k not in ("APP_ENV", "IS_CLOUD", "RENDER", "MUSIC_DIR")}
        with mock.patch.dict(os.environ, {**clean, **env}, clear=True):
            return importlib.reload(main)

    def tearDown(self):
        self.reload()

    def test_local_default(self):
        module = self.reload()
        client = TestClient(module.app)
        self.assertEqual(client.get("/health").json()["environment"], "local")
        self.assertEqual(client.get("/api/config").json()["environment"], "local")

    def test_cloud_defaults_to_production_and_can_be_named_uat(self):
        self.assertEqual(self.reload(IS_CLOUD="1").APP_ENV, "production")
        self.assertEqual(self.reload(IS_CLOUD="1", APP_ENV="UAT").APP_ENV, "uat")

    def test_music_folder_can_be_overridden(self):
        with tempfile.TemporaryDirectory() as folder:
            self.assertEqual(str(self.reload(MUSIC_DIR=folder).MUSIC_DIR), folder)


if __name__ == "__main__":
    unittest.main()


class DesktopSettings(unittest.TestCase):
    def _fresh_main(self, **env):
        import importlib
        import os
        from unittest import mock
        clean = {k: v for k, v in os.environ.items()
                 if k not in ("RENDER", "IS_CLOUD", "MUSIC_DIR", "WHISPER_MODEL", "APP_ENV")}
        with mock.patch.dict(os.environ, {**clean, **env}, clear=True):
            return importlib.reload(main)

    def tearDown(self):
        self._fresh_main()

    def test_music_folder_defaults_to_the_users_own_music_folder(self):
        from pathlib import Path
        self.assertEqual(self._fresh_main().MUSIC_DIR, Path.home() / "Music")

    def test_whisper_model_can_be_chosen_and_bad_names_fall_back(self):
        self.assertEqual(self._fresh_main()._model_size, "small")
        self.assertEqual(self._fresh_main(WHISPER_MODEL="large-v3")._model_size, "large-v3")
        self.assertEqual(self._fresh_main(WHISPER_MODEL="../evil")._model_size, "small")


class VideoErrors(unittest.TestCase):
    def test_raw_tool_errors_become_plain_sentences(self):
        cases = {
            "ERROR: [SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed": "secure connection",
            "ERROR: Unsupported URL: https://example.com": "not a video page",
            "ERROR: [youtube] abc: Video unavailable": "not available",
            "ERROR: [youtube] abc: Sign in to confirm you are not a bot": "refused",
            "": "could not be read",
        }
        for raw, expected in cases.items():
            message = main._friendly_video_error(raw)
            self.assertIn(expected, message)
            self.assertNotIn("ERROR", message)
            self.assertNotIn("yt-dlp", message)


class Housekeeping(unittest.TestCase):
    def test_requirements_are_pinned(self):
        from pathlib import Path
        root = Path(main.__file__).parent
        for name in ("requirements.txt", "requirements-cloud.txt"):
            for line in (root / name).read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                self.assertTrue("==" in line or line.startswith("yt-dlp>="), f"{name}: {line}")


class PageCaching(unittest.TestCase):
    def test_page_is_rechecked_on_every_visit(self):
        from fastapi.testclient import TestClient
        response = TestClient(main.app).get("/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers.get("cache-control"), "no-cache")


class ConsoleEncoding(unittest.TestCase):
    def test_printing_a_song_name_the_console_cannot_show_does_not_crash(self):
        import os, subprocess, sys
        root = os.path.dirname(os.path.abspath(main.__file__))
        result = subprocess.run(
            [sys.executable, "-c", "import main; print('Transcribing: \ud55c\uae00 \ub178\ub798.mp3')"],
            cwd=root, env={**os.environ, "PYTHONIOENCODING": "gbk"}, capture_output=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr[-300:])
