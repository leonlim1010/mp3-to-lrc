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

    def test_save_without_mpeg_sync_preserves_payload(self):
        # A truncated audio payload reproduces the old parser failure. Editing
        # its ID3 header should preserve that payload, not attempt audio repair.
        payload = b"\xff\xfb\x90\x00" + b"\x00" * 20
        self.path.write_bytes(payload)
        tags = ID3()
        tags.add(TIT2(encoding=3, text="Original"))
        tags.save(self.path, v2_version=3)
        with self.assertRaises(HeaderNotFoundError):
            MP3(self.path)
        self.write(self.cover)
        self.assertEqual(str(ID3(self.path)["TIT2"]), "中文 Title")
        self.assertEqual(self.payload(), payload)
        self.assertEqual(ID3(self.path).getall("APIC")[0].data, self.cover_bytes)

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
        self.path.write_bytes(b"\xff\xfb\x90\x00" + b"\x00" * 20)
        with patch.object(main, "MUSIC_DIR", self.path.parent):
            result = asyncio.run(main.update_tags(
                filename=self.path.name, title="Title", artist="Artist", album="",
                year="", genre="", cover_data=self.cover,
            ))
        self.assertEqual(json.loads(result.body), {"saved": "song.mp3"})
        self.assertEqual(str(ID3(self.path)["TIT2"]), "Title")

    def test_uploaded_save_endpoint(self):
        self.path.write_bytes(b"\xff\xfb\x90\x00" + b"\x00" * 20)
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
