"""Offline checks for recorder ingestion, XML migration and sender lookups."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest

TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))
from danmaku_store import DanmakuStore

UID = "12345678901234567890"
TS = 1700000000123


def line(text, uid=UID, ts=TS, attrs=""):
    return f'<d p="1.23,1,25,16777215,{ts},0,{uid},0"{attrs}>{text}</d>\n'


class DanmakuStoreTests(unittest.TestCase):
    def setUp(self):
        scratch = TOOLS.parent / ".tmp"
        scratch.mkdir(exist_ok=True)
        directory = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.db = self.root / "未创建 目录" / "弹幕.sqlite3"
        self.store = DanmakuStore(self.db)
        self.addCleanup(self.store.close)

    def xml(self, body, room="312", name="第一场.xml"):
        path = self.root / name
        path.write_text('<?xml version="1.0" encoding="UTF-8"?>'
                        f'<i><chatserver>chat.bilibili.com</chatserver><chatid>{room}</chatid>'
                        f'<mission>0</mission>\n{body}</i>\n', encoding="utf-8")
        return path

    def test_empty_lookup_does_not_create_database(self):
        self.assertEqual(self.store.search(UID), {
            "uid": UID, "nick": "", "total": 0, "last": 0, "rooms": [], "items": [], "more": False})
        self.assertFalse(self.db.parent.exists())

    def test_snapshot_pagination_filters_and_latest_nickname(self):
        for room, offset, nick, text in [
            ("321", 0, "旧名", "较早"), ("111", 1, "新名", "重复"),
            ("321", 1, "", "重复"), ("111", 1, "", "%_字面量"), ("321", 2, "", "较晚"),
        ]:
            self.assertTrue(self.store.enqueue(room, UID, TS + offset, nick, text))
        self.store.enqueue("111", "123", TS + 1, "其他人", "重复")
        self.store.close()
        self.assertFalse(self.store.enqueue("111", UID, TS, "昵称", "退出后"))
        self.assertEqual(self.store.status(), {"pending": 0, "dropped": 0, "error": ""})
        data = self.store.search(UID, start_ms=TS + 1, end_ms=TS + 2, limit=2)
        self.assertEqual(data["nick"], "新名")
        self.assertEqual(data["total"], 3)
        self.assertEqual(data["last"], TS + 1)
        self.assertEqual(data["rooms"], [{"room": "111", "count": 2, "last": TS + 1},
                                         {"room": "321", "count": 1, "last": TS + 1}])
        self.assertTrue(data["more"])
        last = data["items"][-1]
        page = self.store.search(UID, before=(last["ts"], last["id"]), start_ms=TS + 1, end_ms=TS + 2)
        self.assertEqual(len(page["items"]), 1)
        self.assertFalse(page["more"])
        self.assertEqual(len({r["id"] for r in data["items"] + page["items"]}), 3)
        filtered = self.store.search(UID, room="111", keyword="%_")
        self.assertEqual(filtered["total"], 5)
        self.assertEqual([r["text"] for r in filtered["items"]], ["%_字面量"])
        self.assertFalse(self.store.search(UID, room="321", keyword="%_")["items"])

    def test_live_writer_flushes_without_close_and_survives_brief_lock(self):
        self.store.enqueue("12", UID, TS, "新名", "底稿")
        deadline = time.monotonic() + 5
        while self.store.status()["pending"] and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertEqual(self.store.search(UID)["total"], 1)
        with closing(sqlite3.connect(self.db, timeout=5)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            db.execute("BEGIN IMMEDIATE")
            for i in range(1100):
                self.assertTrue(self.store.enqueue("12", UID, TS + i, "", str(i)))
            self.assertEqual(self.store.search(UID)["total"], 1)
            db.rollback()
        self.store.close()
        self.assertEqual(self.store.search(UID)["total"], 1101)
        self.assertEqual(self.store.status()["dropped"], 0)

    def test_storage_failure_is_reported(self):
        self.db.parent.write_text("not a folder")
        self.assertTrue(self.store.enqueue("12", UID, TS, "", "test"))
        self.store.close()
        state = self.store.status()
        self.assertEqual((state["pending"], state["dropped"]), (0, 1))
        self.assertIn("弹幕写入失败", state["error"])

    def test_xml_chatid_escaped_text_and_duplicate_file(self):
        body = line("甲 &amp; 乙 &lt;3") * 2
        body += line("匿名", uid="0") + line("哈希", uid="ff00") + line("时间无效", ts=0)
        source = self.xml(body)
        self.assertEqual(self.store.import_xml(source), {"imported": 2, "skipped": 3, "duplicate": False})
        copy = self.root / "副本.xml"
        copy.write_bytes(source.read_bytes())
        other = DanmakuStore(self.db)
        self.addCleanup(other.close)
        self.assertTrue(other.import_xml(copy)["duplicate"])
        result = other.search(UID)
        self.assertEqual((result["total"], result["nick"], result["last"]), (2, "", TS))
        self.assertEqual(result["rooms"][0]["room"], "312")
        self.assertEqual([i["text"] for i in result["items"]], ["甲 & 乙 <3"] * 2)

    def test_marked_xml_waits_for_live_batch_and_recovers_absent_rows(self):
        path = self.xml(line("实时", attrs=' archived="1"') + line("缺失", attrs=' archived="1"'))
        self.store.enqueue("312", UID, TS, "新名", "实时")
        self.assertEqual(self.store.import_xml(path), {"imported": 1, "skipped": 1, "duplicate": False})
        self.assertTrue(self.store.import_xml(path)["duplicate"])
        self.assertEqual(self.store.search(UID)["total"], 2)
        fresh = DanmakuStore(self.root / "新库.sqlite3")
        self.addCleanup(fresh.close)
        self.assertEqual(fresh.import_xml(path)["imported"], 2)

    def test_concurrent_import_and_live_recording(self):
        path = self.xml(line("你好") * 1501)
        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(self.store.import_xml, path) for _ in range(2)]
            self.store.enqueue("321", UID, TS + 1, "昵称", "直播")
            self.assertEqual(sum(task.result()["imported"] for task in jobs), 1501)
        self.store.close()
        self.assertEqual(self.store.search(UID)["total"], 1502)

    def test_interrupted_import_resumes_without_duplicates(self):
        path = self.xml(line("相同") * 700 + line("失败点"))
        self.store.import_xml(self.xml(line("另一用户", uid="3"), name="初始化.xml"))
        with closing(sqlite3.connect(self.db, timeout=5)) as db:
            db.execute("CREATE TRIGGER stop_import BEFORE INSERT ON messages WHEN NEW.text='失败点' "
                       "BEGIN SELECT RAISE(ABORT, '模拟中断'); END")
            with self.assertRaises(sqlite3.IntegrityError):
                self.store.import_xml(path)
            self.assertEqual(self.store.search(UID)["total"], 500)
            db.execute("DROP TRIGGER stop_import")
        self.assertEqual(self.store.import_xml(path)["imported"], 201)
        self.assertEqual(self.store.search(UID)["total"], 701)

    def test_invalid_xml_never_imports_partial_rows(self):
        path = self.root / "损坏.xml"
        for body in [
            "<i><chatid>1</chatid>" + line("已解析") * 501,
            "<i>" + line("没有房号") + "</i>",
            "<i><chatid>1</chatid><chatid>2</chatid></i>",
            '<!DOCTYPE i [<!ENTITY x "测试">]><i><chatid>1</chatid>' + line("&x;") + "</i>",
        ]:
            with self.subTest(content=body[:32]):
                path.write_text(body, encoding="utf-8")
                with self.assertRaises(ValueError):
                    self.store.import_xml(path)
                self.assertFalse(self.db.exists())


if __name__ == "__main__":
    unittest.main()
