"""Offline integration tests for the recorder's local archive HTTP endpoints."""
import datetime
import http.client
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))
import serve
from danmaku_store import DanmakuStore


class ArchiveAPITest(unittest.TestCase):
    def setUp(self):
        scratch = TOOLS.parent / ".tmp"
        scratch.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.uid = "98765432101234567"
        self.ts = int(datetime.datetime(2026, 12, 20).timestamp()) * 1000
        self.db = DanmakuStore(self.root / "dm.sqlite3")
        self.addCleanup(self.db.close)
        job = dict(serve.DM_IMPORT_JOB, running=False)
        env = patch.multiple(serve, REC_FILE=str(self.root / "rooms.json"), DM_STORE=self.db,
                             DM_IMPORT_JOB=job, DM_IMPORT_THREAD=None, DM_IMPORT_STOP=threading.Event(),
                             RC_XML_OPEN=set(), RC_RT={}, RC_DM={}, load_stations=lambda: [])
        env.start()
        self.addCleanup(env.stop)
        self.recordings = self.root / "过往录播"
        self.recordings.mkdir()
        serve._rc_save({"settings": {"dir": str(self.recordings), "auto": False},
                        "rooms": [{"room": "123", "name": "甲", "dir": str(self.recordings)},
                                  {"room": "456", "name": "乙"}]})
        httpd = serve.LocalServer(("127.0.0.1", 0), serve.Handler)
        self.port = httpd.server_port
        self.addCleanup(httpd.server_close)
        threading.Thread(target=httpd.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(httpd.shutdown)

    def request(self, path, payload=None, expected=200, origin=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            headers = {"Content-Type": "application/json"}
            if origin:
                headers["Origin"] = origin
            body = json.dumps(payload) if payload is not None else None
            conn.request("POST" if body else "GET", "/api/danmaku/" + path, body, headers)
            res = conn.getresponse()
            data = json.loads(res.read())
            self.assertEqual(res.status, expected, data)
            self.assertEqual(res.getheader("Cache-Control"), "no-store")
            return data
        finally:
            conn.close()

    def scan(self, obj):
        self.request("import", obj, 202)
        serve.DM_IMPORT_THREAD.join(5)
        result = self.request("status")["job"]
        self.assertFalse(result["running"])
        return result

    def test_scan_shared_dir_and_filter_without_stations(self):
        def xml(room, times):
            rows = "".join('<d p="0,1,25,0,%d,0,%s,0">第%d条 &amp; 测试</d>' %
                           (ts, self.uid, i) for i, ts in enumerate(times))
            return "<i><chatid>%s</chatid>%s</i>" % (room, rows)

        (self.recordings / "a.xml").write_text(xml(123, [self.ts] * 51), encoding="utf-8")
        (self.recordings / "b.XML").write_text(xml(456, [self.ts-1, self.ts+1]), encoding="utf-8")
        (self.recordings / "bad.xml").write_text("<i>", encoding="utf-8")
        current = self.recordings / "current.xml"
        current.write_text(xml(456, [self.ts+2]), encoding="utf-8")
        serve.RC_XML_OPEN.add(str(current))
        job = self.scan({})
        self.assertEqual((job["files"], job["imported"], job["failed"]), (3, 53, 1))
        job = self.scan({"dir": str(self.recordings)})
        self.assertEqual((job["imported"], job["duplicates"]), (0, 2))
        base = "search?uid=" + self.uid
        self.assertEqual(self.request(base)["total"], 53)
        day = base + "&start=2026-12-20&end=2026-12-20"
        first = self.request(day)
        self.assertEqual(first["total"], 52)
        self.assertEqual([r["name"] for r in first["rooms"]], ["甲", "乙"])
        self.assertTrue(first["more"])
        last = first["items"][-1]
        second = self.request(day + "&before=%d.%d" % (last["ts"], last["id"]))
        self.assertFalse(second["more"])
        ids = {r["id"] for r in first["items"] + second["items"]}
        self.assertEqual(len(ids), 52)
        match = self.request(day + "&" + urlencode({"room": "456", "keyword": "第1条 &"}))
        self.assertEqual(match["rooms"], first["rooms"])
        self.assertEqual([row["text"] for row in match["items"]], ["第1条 & 测试"])

    def test_old_short_room_and_current_room_share_counts_and_filter(self):
        doc = serve._rc_doc()
        doc["rooms"][0]["realRoom"] = "88888"
        serve._rc_save(doc)
        for room in ("123", "88888", "456"):
            self.db.enqueue(room, self.uid, self.ts, "观众", room)
        self.db.close()
        result = self.request("search?uid=" + self.uid + "&room=88888")
        self.assertEqual([r["count"] for r in result["rooms"]], [2, 1])
        self.assertEqual([r["name"] for r in result["items"]], ["甲", "甲"])
        self.assertEqual({r["room"] for r in result["items"]}, {"88888"})

    def test_reject_bad_inputs_and_cross_origin(self):
        for value in ("uid=0", "uid=123abc", "uid=1&room=-1", "uid=1&before=123.0",
                      "uid=1&start=2026-02-30", "uid=1&start=2026-12-21&end=2026-12-20"):
            with self.subTest(value=value):
                self.assertTrue(self.request("search?" + value, expected=400)["error"])
        self.request("import", {"dir": "../"}, 400)
        self.request("import", {}, 403, "https://example.org")
        self.request("search?uid=1", expected=403, origin="https://example.org")
        self.assertEqual(self.request("search?uid=1")["items"], [])
        self.assertFalse((self.root / "dm.sqlite3").exists())
