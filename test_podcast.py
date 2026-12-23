import os
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock

import app
from jobs import JobStore


class PodcastTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name)
        self.client = app.app.test_client()

    def tearDown(self):
        self.temp.cleanup()

    def test_disconnect_resume_and_no_duplicate(self):
        started = threading.Event()
        release = threading.Event()
        calls = []
        def processor(url, progress):
            calls.append(url)
            progress("Расшифровываю")
            started.set()
            release.wait(5)
            return "<h1>Готово</h1>"
        store = JobStore(self.path, processor)
        job_id = "a" * 32
        with patch.object(app, "jobs", store), patch.dict(os.environ, {"OPENAI_API_KEY":"test"}):
            first = self.client.post("/api/brief", json={"url":"https://example.com/episode", "job_id":job_id})
            self.assertEqual(first.status_code, 202)
            self.assertTrue(started.wait(1))
            self.assertEqual(self.client.post("/api/brief", json={"url":"https://example.com/episode", "job_id":job_id}).status_code, 202)
            self.assertEqual(self.client.post("/api/brief", json={"url":"https://example.com/other", "job_id":job_id}).status_code, 409)
            self.assertEqual(self.client.post("/api/brief", json={"url":"https://example.com/other", "job_id":"b"*32}).status_code, 409)
            self.assertEqual(app.app.test_client().get("/api/brief/"+job_id).json["state"], "running")
            release.set()
            for _ in range(100):
                state = app.app.test_client().get("/api/brief/"+job_id)
                if state.json["state"] == "complete":
                    break
                time.sleep(.02)
            self.assertEqual(state.json["summary_html"], "<h1>Готово</h1>")
            self.assertEqual(len(calls), 1)
            self.assertNotIn("url_hash", state.json)
            self.assertEqual(state.headers["Cache-Control"], "no-store")
            self.assertEqual(self.client.get("/api/brief/"+"c"*32).status_code, 404)
            self.assertEqual(self.client.post("/api/export/docx",json={"summary_html":state.json["summary_html"]}).status_code, 200)
            self.assertEqual(JobStore(self.path, processor).get(job_id)["state"], "complete")

    def test_interrupted_worker(self):
        store = JobStore(self.path, lambda *args: "")
        job_id = "d"*32
        store._write({"job_id": job_id, "state":"running", "message":"processing","url_hash":"x"})
        self.assertEqual(store.get(job_id)["state"], "failed")

    def test_direct_size_guard(self):
        response = MagicMock()
        response.__enter__.return_value = response
        response.headers = {"Content-Length":str(app.MAX_SOURCE_BYTES + 1)}
        with patch.object(app.requests,"get",return_value=response):
            with self.assertRaises(app.SourceTooLarge):
                app.download_direct_audio("https://example.com/a.mp3",self.path)
            self.assertFalse((self.path/"source.mp3").exists())
            response.headers = {}
            response.iter_content.return_value = [b"a"*8,b"b"*8]
            with patch.object(app,"MAX_SOURCE_BYTES",10):
                with self.assertRaises(app.SourceTooLarge):
                    app.download_direct_audio("https://example.com/a.mp3",self.path)
                self.assertEqual((self.path/"source.mp3").stat().st_size,8)

    def test_ytdlp_guard_and_audio_priority(self):
        class FakeYDL:
            def __init__(self,options):
                self.options = options
                assert options["format"].startswith("bestaudio")
                assert not options["format"].endswith("/best")
                assert options["max_filesize"] == app.MAX_SOURCE_BYTES
            def __enter__(self): return self
            def __exit__(self,*args): pass
            def extract_info(self,url,download):
                self.options["progress_hooks"][0]({"total_bytes_estimate":app.MAX_SOURCE_BYTES+1})
        with patch.object(app,"YoutubeDL",FakeYDL):
            with self.assertRaises(app.SourceTooLarge):
                app.download_audio("https://example.com/video",self.path)

    def test_real_ffmpeg_and_mock_transcription(self):
        source = self.path / "source.wav"
        subprocess.run([app.imageio_ffmpeg.get_ffmpeg_exe(),"-v","error","-f","lavfi","-i","sine=frequency=440:duration=2",str(source)],check=True)
        client = MagicMock()
        client.audio.transcriptions.create.return_value.text = "тест"
        with patch.object(app,"OpenAI",return_value=client):
            self.assertEqual(app.transcribe(source,self.path),"[Часть 1]\nтест")
        self.assertEqual(client.audio.transcriptions.create.call_count,1)
        self.assertTrue((self.path/"part-000.mp3").exists())

    def test_processing_error_retained(self):
        store = JobStore(self.path, lambda *args: (_ for _ in ()).throw(app.SourceTooLarge(app.SIZE_ERROR)))
        job_id = "e"*32
        store.start(job_id,"https://example.com/video")
        for _ in range(100):
            state = store.get(job_id)
            if state["state"] == "failed": break
            time.sleep(.02)
        self.assertEqual(state["message"],app.SIZE_ERROR)

if __name__ == "__main__":
    unittest.main()
