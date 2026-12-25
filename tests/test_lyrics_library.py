"""Tests for the Lyrics screen backend: one file per song, with a status."""
import copy
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

from fastapi import HTTPException
from fastapi.testclient import TestClient

import cloud_store
import main

USER = cloud_store.Identity(id="user-1", email=None, is_anonymous=True, token="t")
AUTH = {"Authorization": "Bearer t"}


def _identity_or_401(request):
    if not request.headers.get("authorization"):
        raise HTTPException(status_code=401, detail="Sign in or start a guest session first.")
    return USER


class FakeStore:
    """Stands in for the Supabase table, including the status rule."""
    ALLOWED = {"original", "modified", "draft", "corrected", "synced"}

    def __init__(self):
        self.rows = {}

    def save_lrc(self, who, filename, content, status="original"):
        assert status in self.ALLOWED
        row = {"id": str(uuid.uuid4()), "user_id": who.id, "filename": filename,
               "lrc_content": content, "status": status, "original_content": None,
               "updated_at": "2026-12-25T00:00:00+00:00"}
        self.rows[row["id"]] = row
        return copy.deepcopy(row)

    def list_lrc(self, who, status=None):
        return [copy.deepcopy(r) for r in self.rows.values() if not status or r["status"] == status]

    def get_lrc(self, who, record_id):
        if record_id not in self.rows:
            raise HTTPException(status_code=404, detail="LRC file not found.")
        return copy.deepcopy(self.rows[record_id])

    def update_lrc(self, who, record_id, values):
        assert values.get("status", "draft") in self.ALLOWED
        self.rows[record_id].update(values)
        return copy.deepcopy(self.rows[record_id])


class BaseCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.music = Path(self.tmp.name) / "music"
        self.music.mkdir()
        self.patch(main, "MUSIC_DIR", self.music)
        self.patch(main, "IS_CLOUD", False)
        self.client = TestClient(main.app)

    def patch(self, target, name, value):
        patcher = mock.patch.object(target, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, name, content):
        (self.music / name).write_text(content, encoding="utf-8")

    def cloud(self):
        self.store = FakeStore()
        self.patch(main, "IS_CLOUD", True)
        self.patch(cloud_store, "ENABLED", True)
        self.patch(cloud_store, "identity", _identity_or_401)
        for name in ("save_lrc", "list_lrc", "get_lrc", "update_lrc"):
            self.patch(cloud_store, name, getattr(self.store, name))


LINES = [{"seconds": 1.0, "text": "first line"}, {"seconds": 4.5, "text": "second line"}]


class LocalLibrary(BaseCase):
    def test_lists_every_lrc_with_a_status_from_old_names(self):
        self.write("Song.lrc", "[00:01.00] a")
        self.write("Old_modified.lrc", "[00:01.00] a")
        self.write("Done_saved.lrc", "[00:01.00] a")
        files = {f["name"]: f["status"] for f in self.client.get("/api/lyrics").json()["files"]}
        self.assertEqual(files, {"Song.lrc": "draft", "Old_modified.lrc": "corrected",
                                 "Done_saved.lrc": "synced"})

    def test_listing_does_not_create_anything_in_the_music_folder(self):
        self.write("Song.lrc", "[00:01.00] a")
        self.client.get("/api/lyrics")
        self.client.get("/api/lyrics/Song.lrc")
        self.assertEqual(sorted(p.name for p in self.music.iterdir()), ["Song.lrc"])

    def test_open_returns_lines_in_seconds_and_the_matching_mp3(self):
        self.write("Song.lrc", "[00:01.00] a\n[01:02.50] b")
        (self.music / "Song.mp3").write_bytes(b"x")
        data = self.client.get("/api/lyrics/Song.lrc").json()
        self.assertEqual(data["lines"], [{"seconds": 1.0, "text": "a"}, {"seconds": 62.5, "text": "b"}])
        self.assertEqual(data["audio"], "Song.mp3")
        self.assertFalse(data["has_original"])

    def test_old_suffix_files_find_their_mp3(self):
        self.write("Song_modified.lrc", "[00:01.00] a")
        (self.music / "Song.mp3").write_bytes(b"x")
        self.assertEqual(self.client.get("/api/lyrics/Song_modified.lrc").json()["audio"], "Song.mp3")

    def test_save_keeps_the_name_and_records_the_status(self):
        self.write("Song.lrc", "[00:01.00] frist lien")
        saved = self.client.put("/api/lyrics/Song.lrc", json={"lines": LINES, "status": "corrected"})
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(saved.json()["name"], "Song.lrc")
        self.assertEqual((self.music / "Song.lrc").read_text(encoding="utf-8"),
                         "[00:01.00] first line\n[00:04.50] second line")
        self.assertEqual([p.name for p in self.music.glob("*.lrc")], ["Song.lrc"])
        listed = self.client.get("/api/lyrics").json()["files"]
        self.assertEqual(listed[0]["status"], "corrected")

    def test_lines_can_be_added_and_removed(self):
        self.write("Song.lrc", "[00:01.00] a\n[00:02.00] b\n[00:03.00] c")
        more = [{"seconds": 0.5, "text": "intro"}] + LINES + [{"seconds": 9, "text": "x"},
                                                                {"seconds": 12, "text": "y"}]
        self.assertEqual(self.client.put("/api/lyrics/Song.lrc",
                                         json={"lines": more, "status": "synced"}).status_code, 200)
        self.assertEqual(len(self.client.get("/api/lyrics/Song.lrc").json()["lines"]), 5)
        self.client.put("/api/lyrics/Song.lrc", json={"lines": LINES[:1], "status": "synced"})
        self.assertEqual(len(self.client.get("/api/lyrics/Song.lrc").json()["lines"]), 1)

    def test_first_save_keeps_the_original_and_revert_restores_it(self):
        original = "[00:01.00] frist lien"
        self.write("Song.lrc", original)
        self.client.put("/api/lyrics/Song.lrc", json={"lines": LINES, "status": "corrected"})
        self.client.put("/api/lyrics/Song.lrc",
                        json={"lines": [{"seconds": 2, "text": "again"}], "status": "synced"})
        self.assertEqual((self.music / ".soniscript" / "originals" / "Song.lrc")
                         .read_text(encoding="utf-8"), original)
        self.assertTrue(self.client.get("/api/lyrics/Song.lrc").json()["has_original"])
        reverted = self.client.post("/api/lyrics/Song.lrc/revert")
        self.assertEqual(reverted.status_code, 200)
        self.assertEqual(reverted.json()["status"], "draft")
        self.assertEqual((self.music / "Song.lrc").read_text(encoding="utf-8"), original)

    def test_revert_without_a_backup_is_refused(self):
        self.write("Song.lrc", "[00:01.00] a")
        self.assertEqual(self.client.post("/api/lyrics/Song.lrc/revert").status_code, 404)

    def test_header_lines_survive_a_save(self):
        self.write("Song.lrc", "[ar:Artist]\n[ti:Title]\n[00:01.00] a")
        self.assertEqual(self.client.get("/api/lyrics/Song.lrc").json()["header"],
                         ["[ar:Artist]", "[ti:Title]"])
        self.client.put("/api/lyrics/Song.lrc", json={"lines": LINES, "status": "corrected"})
        self.assertTrue((self.music / "Song.lrc").read_text(encoding="utf-8")
                        .startswith("[ar:Artist]\n[ti:Title]\n[00:01.00] first line"))

    def test_bad_saves_change_nothing(self):
        self.write("Song.lrc", "[00:01.00] a")
        cases = [
            {"lines": [], "status": "corrected"},
            {"lines": LINES, "status": "finished"},
            {"lines": [{"seconds": -1, "text": "a"}], "status": "corrected"},
            {"lines": [{"seconds": 999999, "text": "a"}], "status": "corrected"},
        ]
        for body in cases:
            self.assertEqual(self.client.put("/api/lyrics/Song.lrc", json=body).status_code, 400, body)
        self.assertEqual((self.music / "Song.lrc").read_text(encoding="utf-8"), "[00:01.00] a")
        self.assertFalse((self.music / ".soniscript").exists())

    def test_text_is_kept_on_one_line(self):
        self.write("Song.lrc", "[00:01.00] a")
        self.client.put("/api/lyrics/Song.lrc", json={
            "lines": [{"seconds": 1, "text": "one\n[00:09.00] injected"}], "status": "corrected"})
        self.assertEqual(len((self.music / "Song.lrc").read_text(encoding="utf-8").splitlines()), 1)

    def test_paths_outside_the_music_folder_are_refused(self):
        outside = Path(self.tmp.name) / "outside.lrc"
        outside.write_text("[00:01.00] secret", encoding="utf-8")
        for name in ("..%5Coutside.lrc", "..%2Foutside.lrc"):
            self.assertIn(self.client.get(f"/api/lyrics/{name}").status_code, (400, 404))
            self.assertIn(self.client.put(f"/api/lyrics/{name}",
                                          json={"lines": LINES, "status": "synced"}).status_code, (400, 404))
        self.assertEqual(outside.read_text(encoding="utf-8"), "[00:01.00] secret")

    def test_import_adds_a_file_but_never_replaces_one(self):
        ok = self.client.post("/api/lyrics/import", json={"name": "New.lrc", "content": "[00:01.00] a"})
        self.assertEqual(ok.status_code, 200)
        self.assertTrue((self.music / "New.lrc").exists())
        again = self.client.post("/api/lyrics/import", json={"name": "New.lrc", "content": "[00:02.00] b"})
        self.assertEqual(again.status_code, 409)
        self.assertEqual((self.music / "New.lrc").read_text(encoding="utf-8"), "[00:01.00] a")
        for body in ({"name": "x.txt", "content": "[00:01.00] a"},
                     {"name": "x.lrc", "content": "no timed lines"},
                     {"name": "..\\..\\evil.lrc", "content": "[00:01.00] a"}):
            response = self.client.post("/api/lyrics/import", json=body)
            if response.status_code == 200:      # traversal names are reduced to the bare file name
                self.assertEqual(response.json()["name"], "evil.lrc")
            else:
                self.assertEqual(response.status_code, 400, body)
        self.assertFalse((Path(self.tmp.name) / "evil.lrc").exists())

    def test_a_new_transcription_never_silently_replaces_corrected_lyrics(self):
        self.write("song.lrc", "[00:01.00] a")
        self.client.put("/api/lyrics/song.lrc", json={"lines": LINES, "status": "synced"})
        kept = (self.music / "song.lrc").read_text(encoding="utf-8")
        self.patch(main, "transcribe_audio", lambda _p: [{"start": 0.0, "text": "fresh"}])
        mp3 = Path(__file__).with_name("test_1s.mp3").read_bytes()
        refused = self.client.post("/transcribe", files={"audio_file": ("song.mp3", mp3, "audio/mpeg")})
        self.assertEqual(refused.status_code, 409)
        self.assertEqual((self.music / "song.lrc").read_text(encoding="utf-8"), kept)

    def test_a_draft_can_be_transcribed_again_without_asking(self):
        self.write("song.lrc", "[00:01.00] a")
        self.patch(main, "transcribe_audio", lambda _p: [{"start": 0.0, "text": "fresh"}])
        mp3 = Path(__file__).with_name("test_1s.mp3").read_bytes()
        self.assertEqual(self.client.post(
            "/transcribe", files={"audio_file": ("song.mp3", mp3, "audio/mpeg")}).status_code, 200)
        self.assertIn("fresh", (self.music / "song.lrc").read_text(encoding="utf-8"))

    def test_a_confirmed_new_transcription_starts_again_as_a_draft(self):
        self.write("song.lrc", "[00:01.00] a")
        self.client.put("/api/lyrics/song.lrc", json={"lines": LINES, "status": "synced"})
        self.patch(main, "transcribe_audio", lambda _p: [{"start": 0.0, "text": "fresh"}])
        mp3 = Path(__file__).with_name("test_1s.mp3").read_bytes()
        self.assertEqual(self.client.post(
            "/transcribe", files={"audio_file": ("song.mp3", mp3, "audio/mpeg")},
            data={"replace": "1"}).status_code, 200)
        data = self.client.get("/api/lyrics/song.lrc").json()
        self.assertEqual((data["status"], data["has_original"]), ("draft", False))

    def test_align_uses_the_lines_sent_and_saves_nothing(self):
        self.write("Song.lrc", "[00:01.00] a")
        response = self.client.post("/api/lyrics/align", json={
            "lines": [{"seconds": 1, "text": "helo wrld"}, {"seconds": 5, "text": "secnd line here"}],
            "reference": "Hello world\nSecond line here"})
        self.assertEqual(response.status_code, 200)
        proposed = [line["proposed"] for line in response.json()["lines"]]
        self.assertEqual(len(proposed), 2)
        self.assertEqual(response.json()["lines"][0]["timestamp_str"], "[00:01.00]")
        self.assertEqual((self.music / "Song.lrc").read_text(encoding="utf-8"), "[00:01.00] a")


class CloudLibrary(BaseCase):
    def setUp(self):
        super().setUp()
        self.cloud()

    def test_every_endpoint_needs_a_session(self):
        calls = [("get", "/api/lyrics", None), ("get", "/api/lyrics/abc", None),
                 ("put", "/api/lyrics/abc", {"lines": LINES, "status": "synced"}),
                 ("post", "/api/lyrics/abc/revert", None),
                 ("post", "/api/lyrics/import", {"name": "a.lrc", "content": "[00:01.00] a"}),
                 ("post", "/api/lyrics/align", {"lines": LINES, "reference": "x"})]
        for method, path, body in calls:
            response = self.client.request(method, path, json=body)
            self.assertEqual(response.status_code, 401, path)

    def test_old_records_show_a_status(self):
        self.store.save_lrc(USER, "A.lrc", "[00:01.00] a", "original")
        self.store.save_lrc(USER, "B_modified.lrc", "[00:01.00] a", "modified")
        self.store.save_lrc(USER, "C_saved.lrc", "[00:01.00] a", "original")
        files = {f["name"]: f["status"]
                 for f in self.client.get("/api/lyrics", headers=AUTH).json()["files"]}
        self.assertEqual(files, {"A.lrc": "draft", "B_modified.lrc": "corrected", "C_saved.lrc": "synced"})

    def test_save_updates_the_same_record_and_keeps_the_original(self):
        record = self.store.save_lrc(USER, "Song.lrc", "[00:01.00] frist lien")
        url = f"/api/lyrics/{record['id']}"
        first = self.client.put(url, headers=AUTH, json={"lines": LINES, "status": "corrected"})
        self.assertEqual(first.status_code, 200)
        self.client.put(url, headers=AUTH,
                        json={"lines": [{"seconds": 2, "text": "x"}], "status": "synced"})
        self.assertEqual(len(self.store.rows), 1)
        row = self.store.rows[record["id"]]
        self.assertEqual((row["filename"], row["status"]), ("Song.lrc", "synced"))
        self.assertEqual(row["original_content"], "[00:01.00] frist lien")
        self.assertEqual(row["lrc_content"], "[00:02.00] x")

    def test_revert_restores_the_original(self):
        record = self.store.save_lrc(USER, "Song.lrc", "[00:01.00] frist lien")
        url = f"/api/lyrics/{record['id']}"
        self.assertEqual(self.client.post(url + "/revert", headers=AUTH).status_code, 404)
        self.client.put(url, headers=AUTH, json={"lines": LINES, "status": "synced"})
        reverted = self.client.post(url + "/revert", headers=AUTH)
        self.assertEqual(reverted.json()["status"], "draft")
        self.assertEqual(self.store.rows[record["id"]]["lrc_content"], "[00:01.00] frist lien")

    def test_import_creates_a_private_record_and_writes_no_file(self):
        response = self.client.post("/api/lyrics/import", headers=AUTH,
                                    json={"name": "New.lrc", "content": "[00:01.00] a"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(self.store.rows), 1)
        self.assertEqual(list(self.music.iterdir()), [])


class Page(unittest.TestCase):
    def test_page_has_three_tabs_and_no_popups(self):
        static = Path(main.__file__).parent / "static"
        html = (static / "index.html").read_text(encoding="utf-8")
        for tab in ("tab-upload", "tab-lyrics", "tab-tags"):
            self.assertIn(f'id="{tab}"', html)
        for gone in ("tab-editor", "tab-tester", "panel-tester"):
            self.assertNotIn(gone, html)
        self.assertIn("/static/lyrics.js", html)
        for script in ("script.js", "lyrics.js"):
            code = (static / script).read_text(encoding="utf-8")
            self.assertNotRegex(code, r"(?<![\w.])(alert|confirm|prompt)\(")
            self.assertNotIn("/save_modified", code)

    def test_google_buttons_hide_where_google_sign_in_is_off(self):
        static = Path(main.__file__).parent / "static"
        self.assertIn("document.body.dataset.google = 'off'", (static / "auth.js").read_text(encoding="utf-8"))
        self.assertIn('body[data-google="off"] .btn-google', (static / "style.css").read_text(encoding="utf-8"))

    def test_supabase_requests_do_not_wait_for_start_up(self):
        code = (Path(main.__file__).parent / "static" / "auth.js").read_text(encoding="utf-8")
        wrapper = code.split("window.fetch = async function", 1)[1]
        self.assertLess(wrapper.index("!url.startsWith('/')"), wrapper.index("await ready"))
        self.assertIn("global: { fetch: nativeFetch }", code)

    def test_an_expired_email_link_does_not_break_the_session(self):
        code = (Path(main.__file__).parent / "static" / "auth.js").read_text(encoding="utf-8")
        self.assertNotIn("throw new Error(oauthError)", code)
        self.assertIn("That email link has expired or was already used", code)

    def test_tag_download_saves_the_fields_first(self):
        code = (Path(main.__file__).parent / "static" / "script.js").read_text(encoding="utf-8")
        body = code.split("async function downloadTaggedMp3()", 1)[1].split("\nasync function ", 1)[0]
        self.assertLess(body.index("await saveTags()"), body.index("/download?filename="))

    def test_queue_does_not_upload_once_the_daily_limit_is_used(self):
        code = (Path(main.__file__).parent / "static" / "script.js").read_text(encoding="utf-8")
        self.assertIn("window.lastUsage?.remaining === 0", code)
        self.assertIn("item.result.usage?.remaining === 0", code)

    def test_scripts_call_no_function_that_was_removed(self):
        import re
        static = Path(main.__file__).parent / "static"
        code = "\n".join((static / name).read_text(encoding="utf-8")
                         for name in ("auth.js", "script.js", "lyrics.js"))
        defined = set(re.findall(r"function\s+([A-Za-z_$][\w$]*)", code))
        defined |= set(re.findall(r"(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=", code))
        defined |= set(re.findall(r"window\.([A-Za-z_$][\w$]*)\s*=", code))
        html = (static / "index.html").read_text(encoding="utf-8")
        for handler in set(re.findall(r'on(?:click|change|input)="([A-Za-z_$][\w$]*)\(', html)):
            self.assertIn(handler, defined, handler)
        for helper in ("revealMobileWorkspace", "escHtml", "toast", "askConfirm", "switchTab"):
            self.assertIn(helper, defined, helper)
        ids = set(re.findall(r'id="([^"]+)"', html))
        used = set(re.findall(r"getElementById\('([^'`$]+)'\)", code)) | set(re.findall(r"\$\('([^']+)'\)", code))
        self.assertEqual(sorted(used - ids), [])


if __name__ == "__main__":
    unittest.main()


class StampTargetAndMusicFolder(unittest.TestCase):
    """Editing a line's words must not choose what gets stamped; audio can be matched in bulk."""

    @classmethod
    def setUpClass(cls):
        import os
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        read = lambda name: open(os.path.join(root, "static", name), encoding="utf-8").read()
        cls.js, cls.html = read("lyrics.js"), read("index.html")

    def test_focusing_or_clicking_the_words_does_not_move_the_stamp_target(self):
        self.assertNotIn("addEventListener('focusin'", self.js)
        click = self.js.split("els.rows.addEventListener('click'", 1)[1].split("});", 1)[0]
        self.assertIn("contains('ly-time')", click)
        self.assertNotIn("contains('ly-text')", click)
        play_branch = click.split("contains('ly-play')", 1)[1].split("} else if", 1)[0]
        self.assertNotIn("setTarget", play_branch)

    def test_the_target_can_be_chosen_from_the_line_menu(self):
        self.assertIn('data-act="target"', self.html)
        self.assertIn("action === 'target'", self.js)

    def test_the_music_folder_picker_keeps_files_on_the_device(self):
        self.assertIn('id="ly-folder-input"', self.html)
        handler = self.js.split("els.folderInput.addEventListener('change'", 1)[1].split("function loadAudioFor", 1)[0]
        self.assertIn("sessionAudioFiles.set(audioKey(file.name), file)", handler)
        for sender in ("fetch(", "api(", "FormData", "XMLHttpRequest"):
            self.assertNotIn(sender, handler)

    def test_the_folder_picker_is_hidden_on_the_desktop_version(self):
        self.assertIn("els.folderPick.hidden = !cloud", self.js)

    def test_the_audio_name_is_not_squeezed_out_by_the_two_buttons(self):
        import os
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        css = open(os.path.join(root, "static", "style.css"), encoding="utf-8").read()
        row = css.split(".ly-audio-row {", 1)[1].split("}", 1)[0]
        self.assertIn("flex-wrap: wrap", row)
        self.assertIn("flex: 1 1 12rem", css.split(".ly-audio-name {", 1)[1].split("}", 1)[0])
