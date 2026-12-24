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
