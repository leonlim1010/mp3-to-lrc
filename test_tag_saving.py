import asyncio
import base64
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mutagen.id3 import ID3, TIT2
from mutagen.mp3 import MP3, HeaderNotFoundError

import main
from fastapi import HTTPException, UploadFile
from io import BytesIO


class TagSavingTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "song.mp3"
        self.cover_bytes = b"\xff\xd8\xfftest-cover"
        self.cover = "data:image/jpeg;base64," + base64.b64encode(self.cover_bytes).decode()

    def write(self, cover):
        main._write_tags(self.path, "中文 Title", "Artist", "Album", "2026", "Pop", cover)

    def payload(self):
        data = self.path.read_bytes()
        return data[ID3(self.path).size:]

    def test_save_rejects_damaged_audio_without_changing_file(self):
        payload = b"\xff\xfb\x90\x00" + b"\x00" * 20
        self.path.write_bytes(payload)
        tags = ID3()
        tags.add(TIT2(encoding=3, text="Original"))
        tags.save(self.path, v2_version=3)
        with self.assertRaises(HeaderNotFoundError):
            MP3(self.path)
        before = self.path.read_bytes()
        with self.assertRaises(HTTPException) as error:
            self.write(self.cover)
        self.assertEqual(error.exception.status_code, 400)
        self.assertIn("No changes were saved", error.exception.detail)
        self.assertEqual(self.path.read_bytes(), before)

    def test_save_rejects_mp4_renamed_to_mp3_with_and_without_id3(self):
        payload = b"\x00\x00\x00\x18ftypisom" + b"\x00" * 20
        for tagged in (False, True):
            self.path.write_bytes(payload)
            if tagged:
                tags = ID3()
                tags.add(TIT2(encoding=3, text="Original"))
                tags.save(self.path, v2_version=3)
            before = self.path.read_bytes()
            with self.assertRaises(HTTPException) as error:
                self.write(self.cover)
            self.assertEqual(error.exception.status_code, 400)
            self.assertEqual(self.path.read_bytes(), before)

    def test_upload_rejects_renamed_mp4_and_does_not_register_token(self):
        payload = b"\x00\x00\x00\x18ftypisom" + b"\x00" * 20
        uploaded = UploadFile(filename="renamed.mp3", file=BytesIO(payload))
        with patch.object(main.cloud_store, "identity", return_value=object()), \
                patch.object(main, "_tag_tokens", {}), \
                patch.object(main, "_cleanup_old_tokens"), \
                patch.object(main.tempfile, "tempdir", self.directory.name):
            with self.assertRaises(HTTPException) as error:
                asyncio.run(main.upload_tag_mp3(request=None, audio_file=uploaded))
            self.assertEqual(error.exception.status_code, 400)
            self.assertEqual(main._tag_tokens, {})
            self.assertEqual(list(Path(self.directory.name).iterdir()), [])

    def test_valid_mp3_preserves_audio_and_cover_lifecycle(self):
        shutil.copyfile(Path(main.BASE_DIR) / "test_1s.mp3", self.path)
        before = self.path.read_bytes()
        offset = ID3(self.path).size if before.startswith(b"ID3") else 0
        self.write(self.cover)
        self.assertEqual(self.payload(), before[offset:])
        self.assertGreater(MP3(self.path).info.length, 0)
        self.write(None)
        self.assertEqual(ID3(self.path).getall("APIC")[0].data, self.cover_bytes)
        self.write("")
        self.assertEqual(ID3(self.path).getall("APIC"), [])

    def test_local_save_endpoint(self):
        shutil.copyfile(Path(main.BASE_DIR) / "test_1s.mp3", self.path)
        with patch.object(main, "MUSIC_DIR", self.path.parent):
            result = asyncio.run(main.update_tags(
                filename=self.path.name, title="Title", artist="Artist", album="",
                year="", genre="", cover_data=self.cover,
            ))
        self.assertEqual(json.loads(result.body), {"saved": "song.mp3"})
        self.assertEqual(str(ID3(self.path)["TIT2"]), "Title")

    def test_uploaded_save_endpoint(self):
        shutil.copyfile(Path(main.BASE_DIR) / "test_1s.mp3", self.path)
        record = {"path": str(self.path), "filename": "song.mp3"}
        with patch.object(main.cloud_store, "identity", return_value=object()), \
                patch.object(main, "_tag_token_record", return_value=record):
            result = asyncio.run(main.update_uploaded_tags(
                token="test-token", request=None, title="Title", artist="Artist",
                album="", year="", genre="", cover_data=self.cover,
            ))
        self.assertEqual(result, {"saved": "song.mp3"})
        self.assertEqual(ID3(self.path).getall("APIC")[0].data, self.cover_bytes)


if __name__ == "__main__":
    unittest.main()
