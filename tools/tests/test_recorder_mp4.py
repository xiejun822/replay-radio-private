"""Run with python -B -m unittest discover -s tools/tests -p test_recorder_mp4.py."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))
import serve


class RecorderMP4Test(unittest.TestCase):
    def setUp(self):
        scratch = TOOLS.parent / ".tmp"
        scratch.mkdir(exist_ok=True)
        temp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.flv = self.root / "录像" / "示例主播" / "2026-12-18 示例主播.flv"
        self.flv.parent.mkdir(parents=True)
        self.mp4 = self.flv.with_suffix(".mp4")
        self.request = {"path": str(self.flv)}
        isolated = patch.multiple(serve, REC_FILE=str(self.root / "recorder.json"),
                                  RC_RT={}, RC_PROC={}, RC_DM={}, RC_LOG=[], RC_MP4_JOBS={})
        isolated.start()
        self.addCleanup(isolated.stop)
        serve._rc_save({"settings": {"dir": str(self.root / "录像"), "notify": False},
                        "rooms": [{"room": "123", "name": "示例主播"}]})

    def sample(self):
        ff = shutil.which(os.environ.get("FFMPEG") or "ffmpeg")
        if not ff:
            self.skipTest("需要 FFmpeg")
        self.probe = shutil.which("ffprobe", path=os.path.dirname(ff)) or shutil.which("ffprobe")
        if not self.probe:
            self.skipTest("需要 ffprobe")
        encoder = patch.object(serve, "seg_ffmpeg", return_value=ff)
        encoder.start()
        self.addCleanup(encoder.stop)
        # 模拟断流后文件头没有时长的录像。
        return subprocess.check_output([
            ff, "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=96x64:r=10",
            "-f", "lavfi", "-i", "sine=frequency=440", "-t", "1", "-c:v", "libx264",
            "-bf", "0", "-c:a", "aac", "-flvflags", "no_duration_filesize", "-f", "flv", "-",
        ], timeout=20)

    def wait_result(self):
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            status, body = serve.api_rc_files({})
            self.assertEqual(status, 200, body)
            result = body["files"][0]["mp4"]
            if result["state"] in ("ready", "error"):
                return result
            time.sleep(0.05)
        self.fail("等待 MP4 转换超时")

    def packets(self, path):
        raw = subprocess.check_output([
            self.probe, "-v", "error", "-show_packets", "-show_data_hash", "sha256",
            "-show_entries", "packet=codec_type,data_hash", "-of", "json", str(path),
        ], timeout=15)
        packets = json.loads(raw)["packets"]
        return {kind: [p["data_hash"] for p in packets if p["codec_type"] == kind]
                for kind in ("video", "audio")}

    def test_manual_copy_and_repeat(self):
        original = self.sample()
        self.flv.write_bytes(original)
        xml = self.flv.with_suffix(".xml")
        xml.write_bytes(b"<i/>")
        for _ in range(2):
            status, body = serve.api_rc_mp4(self.request)
            self.assertIn(status, (200, 202), body)
        result = self.wait_result()
        self.assertEqual(result["state"], "ready", result)
        self.assertEqual(Path(result["path"]), self.mp4)
        tracks = self.packets(self.mp4)
        self.assertTrue(tracks["audio"] and tracks["video"])
        self.assertEqual(tracks, self.packets(self.flv))
        self.assertEqual(self.flv.read_bytes(), original)
        self.assertEqual(xml.read_bytes(), b"<i/>")
        self.assertEqual(set(self.flv.parent.iterdir()), {self.flv, self.mp4, xml})

    def test_refuse_active_and_outside(self):
        self.assertFalse(serve._rc_doc()["settings"]["autoMp4"])
        self.flv.write_bytes(b"active")
        serve._rc_rt("123").update(state="recording", file=str(self.flv))
        outside = self.root / "outside.flv"
        outside.write_bytes(b"outside")
        for path in (self.flv, outside):
            status, body = serve.api_rc_mp4({"path": str(path)})
            self.assertEqual(status, 400, body)
            self.assertTrue(body["error"])
            self.assertFalse(path.with_suffix(".mp4").exists())

    def test_existing_mp4_is_kept(self):
        self.flv.write_bytes(b"source")
        self.mp4.write_bytes(b"existing file")
        status, body = serve.api_rc_mp4(self.request)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["mp4"]["state"], "ready")
        self.assertEqual(self.mp4.read_bytes(), b"existing file")

    def test_retry_after_bad_input(self):
        original = self.sample()
        self.flv.write_bytes(b"corrupt")
        serve.api_rc_mp4(self.request)
        self.assertTrue(self.wait_result()["error"])
        self.assertEqual(list(self.flv.parent.iterdir()), [self.flv])
        self.flv.write_bytes(original)
        serve.api_rc_mp4(self.request)
        self.assertEqual(self.wait_result()["state"], "ready")

    def test_auto_reserves_recording_space(self):
        self.flv.write_bytes(b"source")
        serve.api_rc_settings({"autoMp4": True})
        serve._rc_rt("123").update(state="recording", file=str(self.flv))
        serve.RC_PROC["123"] = Mock(stdin=None, **{"poll.return_value": 0})
        with patch.object(shutil, "disk_usage", return_value=Mock(free=serve.RC_MIN_FREE)):
            serve._rc_kill("123", "自动分段", rotate=True)
            self.assertIn("空间", self.wait_result()["error"])
        self.assertEqual(self.flv.read_bytes(), b"source")
        self.assertFalse(self.mp4.exists())

    def test_auto_after_stop_or_stream_end(self):
        self.flv.write_bytes(self.sample())
        status, body = serve.api_rc_settings({"autoMp4": True})
        self.assertEqual(status, 200, body)
        for reason in ("stop", "eof"):
            with self.subTest(reason=reason):
                serve._rc_rt("123").update(state="recording", file=str(self.flv))
                serve.RC_PROC["123"] = Mock(stdin=None, returncode=0, **{"poll.return_value": 0})
                if reason == "stop":
                    serve._rc_kill("123", "手动停止")
                else:
                    serve._rc_tick()
                self.assertEqual(self.wait_result()["state"], "ready")
                self.mp4.unlink()
