"""Offline recorder checks using Bilibili-shaped packets and an isolated database."""
import json
from pathlib import Path
import queue
import socket
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
from xml.etree import ElementTree as ET
import zlib

TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))
import serve
from danmaku_store import DanmakuStore


def message(uid="9007199254740993", text="带牌 & <测试>"):
    info = [[0, 1, 26, 12345, 1700000001234], text, [uid, "观众"], [5, "星光", "主播"]]
    data = json.dumps({"cmd": "DANMU_MSG:4:0:2", "info": info}).encode()
    return serve._bili_pack(data, 5, 0)


class DanmakuLiveTest(unittest.TestCase):
    def setUp(self):
        tmp = TOOLS.parent / ".tmp"
        tmp.mkdir(exist_ok=True)
        temp = tempfile.TemporaryDirectory(dir=tmp)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = DanmakuStore(self.root / "dm.sqlite3")
        self.addCleanup(self.db.close)
        self.rx = queue.Queue()
        self.info = {"room": "8888", "uid": "456", "title": "测试", "living": True}

        def receive(sock, timeout):
            try:
                return 2, self.rx.get(timeout=0.02)
            except queue.Empty:
                raise socket.timeout

        patches = patch.multiple(
            serve, REC_FILE=str(self.root / "recorder.json"), DM_STORE=self.db,
            RC_RT={}, RC_PROC={}, RC_DM={}, RC_LOG=[], RC_XML_OPEN=set(), RC_EXITING=[0],
            _rc_ensure_loop=Mock(), tray_tip=Mock(), self_uid=Mock(return_value=123),
            _rc_room_info=Mock(return_value=self.info), _rc_master=Mock(return_value=("主播", "")),
            _rc_danmu_info=Mock(return_value={"hosts": [{"host": "test", "wss_port": 443}], "token": "test"}),
            _ws_handshake=Mock(), _ws_recv=receive, _ws_send=Mock(),
            bili_buvid3=Mock(return_value="test"), load_credentials=Mock(return_value=("", "")),
        )
        patches.start()
        self.addCleanup(patches.stop)
        self.addCleanup(serve.rc_finalize_all)
        serve._rc_save({"settings": {"dir": str(self.root), "auto": True, "tray": False,
                                     "notify": False, "cover": False},
                        "rooms": [{"room": "123", "name": "主播", "uid": "456"}]})

    def wait_for(self, check):
        deadline = time.monotonic() + 3
        while not check():
            if time.monotonic() > deadline:
                self.fail("等待本地弹幕线程超时")
            time.sleep(.01)

    def state(self):
        doc = serve._rc_doc()
        return serve._rc_room_payload(doc, doc["rooms"][0])

    def start_archive(self):
        self.assertEqual(serve.api_rc_archive({"room": "123", "enabled": True})[0], 200)
        self.rx.put(serve._bili_pack(b'{"code":0}', 8))
        serve._rc_tick()
        self.wait_for(lambda: self.state()["archiveState"] == "recording")

    def test_archive_only_room_survives_auto_record_on_restart(self):
        serve.api_rc_remove({"room": "123"})
        code, result = serve.api_rc_add({"input": "123", "archiveOnly": True})
        self.assertEqual((code, result["room"]), (200, "8888"))
        self.assertEqual(serve.api_rc_add({"input": "8888"})[0], 400)
        serve.recorder_kick()
        self.assertFalse(self.state()["enabled"])
        self.assertTrue(self.state()["archive"])
        serve.api_rc_archive({"room": "8888", "enabled": False})
        serve.recorder_kick()
        self.assertFalse(self.state()["enabled"])
        serve.api_rc_start({"room": "8888"})
        self.assertTrue(self.state()["enabled"])

    def test_archive_only_keeps_repeated_messages_and_finishes_at_offline(self):
        self.assertEqual(self.state()["archiveState"], "off")
        with patch.object(serve, "_rc_launch") as launch:
            self.start_archive()
            self.rx.put(serve._bili_pack(zlib.compress(message() * 2 + message(0)), 5, 2))
            self.wait_for(lambda: self.state()["archiveCount"] == 2)
            self.assertTrue(serve._rc_busy())
            self.assertFalse(serve._rc_active_xmls())
            self.assertEqual(serve._rc_busy_n(), 0)
            with patch.object(serve, "_schedule_exit"), patch.object(serve, "_seg_busy", return_value=False):
                serve._exit_now()
            self.assertTrue(serve.RC_EXITING[0])
            self.info["living"] = False
            serve._rc_rt("123")["next"] = 0
            serve._rc_tick()
            launch.assert_not_called()
        self.assertFalse(serve._rc_busy())
        self.assertEqual(self.state()["archiveState"], "waiting")
        self.db.close()
        result = self.db.search("9007199254740993")
        self.assertEqual(result["total"], 2)
        self.assertEqual(result["nick"], "观众")
        self.assertEqual(result["items"][0]["room"], "8888")
        self.assertEqual(result["items"][0]["ts"], 1700000001234)

    def test_medal_xml_switch_and_import(self):
        self.start_archive()
        one = self.root / "一.xml"
        two = self.root / "二.xml"
        serve._rc_dm_start("123", "主播", "8888", xml=(str(one), 1700000000))
        self.rx.put(message())
        self.wait_for(lambda: self.state()["archiveCount"] == 1)
        serve._rc_kill("123", "分段", rotate=True)
        serve._rc_dm_start("123", "主播", "8888", xml=(str(two), 1700000001))
        self.rx.put(message(text="第二段"))
        self.wait_for(lambda: self.state()["archiveCount"] == 2)
        self.assertEqual(serve._rc_active_xmls(), {str(two)})
        serve.api_rc_archive({"room": "123", "enabled": False})
        self.assertEqual(self.state()["archiveState"], "off")
        self.rx.put(message(text="仅 XML"))
        self.wait_for(lambda: "仅 XML" in two.read_text(encoding="utf-8"))
        serve._rc_kill("123")
        serve._ws_handshake.assert_called_once()
        self.assertFalse(serve._rc_active_xmls())
        first = ET.parse(one).find("d")
        self.assertEqual(first.get("archived"), "1")
        self.assertEqual(first.get("p"), "1.23,1,26,12345,1700000001234,0,9007199254740993,0")
        self.assertEqual(first.text, "带牌 & <测试>")
        self.assertEqual([row.get("archived") for row in ET.parse(two).findall("d")], ["1", None])
        self.assertEqual(self.db.import_xml(one)["imported"], 0)
        self.assertEqual(self.db.import_xml(two)["imported"], 1)
        self.assertEqual(self.db.search("9007199254740993")["total"], 3)

    def test_archiving_survives_stop_video_and_quits_without_losing_last_message(self):
        self.start_archive()
        serve.api_rc_start({"room": "123"})
        proc = Mock(stdin=None, pid=1, **{"poll.return_value": None})
        with patch.object(serve, "seg_ffmpeg", return_value="ffmpeg"), \
                patch.object(serve, "live_play_url", return_value={"url": "test"}), \
                patch.object(serve.subprocess, "Popen", return_value=proc):
            serve._rc_tick()
        self.assertEqual(self.state()["state"], "recording")
        self.rx.put(message(text="录像中"))
        self.wait_for(lambda: self.state()["archiveCount"] == 1)
        serve.api_rc_stop({"room": "123"})
        self.assertFalse(self.state()["enabled"])
        self.assertTrue(self.state()["archive"])
        self.rx.put(message(text="停止录像，弹幕继续"))
        self.wait_for(lambda: self.state()["archiveCount"] == 2)
        serve._ws_handshake.assert_called_once()
        serve.rc_finalize_all()
        self.db.close()
        self.assertFalse(serve.RC_DM)
        self.assertEqual(self.db.search("9007199254740993")["total"], 2)

    def test_login_required_and_disable(self):
        serve.self_uid.return_value = 0
        serve.api_rc_archive({"room": "123", "enabled": True})
        serve._rc_tick()
        self.wait_for(lambda: self.state()["archiveState"] == "error")
        self.assertIn("登录", self.state()["archiveError"])
        serve._ws_handshake.assert_not_called()
        serve.api_rc_archive({"room": "123", "enabled": False})
        self.assertFalse(serve.RC_DM)
        self.assertEqual(serve.api_rc_archive({"room": "123", "enabled": "false"})[0], 400)
        self.assertEqual(serve.api_rc_archive({"room": "999", "enabled": True})[0], 404)

    def test_reload_with_duplicate_short_and_long_ids(self):
        self.start_archive()
        doc = serve._rc_doc()
        doc["rooms"].append({"room": "8888", "name": "重复", "archive": True})
        serve._rc_save(doc)
        serve._rc_tick()
        self.assertEqual(list(serve.RC_DM), ["123"])
        self.assertIn("重复", serve._rc_rt("8888")["archiveError"])
        serve.api_rc_remove({"room": "123"})
        self.assertFalse(serve.RC_DM)
