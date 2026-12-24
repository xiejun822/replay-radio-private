"""Local, per-sender archive of public recorder messages."""
from contextlib import closing
import hashlib
from itertools import islice
import os
from pathlib import Path
import queue
import re
import sqlite3
import threading
import time
from xml.etree import ElementTree as ET


_BATCH = 500
_INSERT = "INSERT INTO messages(room,uid,ts,nick,text) VALUES(?,?,?,?,?)"
# An archived marker only confirms that the XML writer queued the message.
# A different machine or a failed disk write can leave this database without it.
_INSERT_XML = """
INSERT INTO messages(room,uid,ts,nick,text)
SELECT ?1,?2,?3,'',?4 WHERE NOT ?5 OR NOT EXISTS (
  SELECT 1 FROM messages WHERE uid=?2 AND room=?1 AND ts=?3 AND text=?4
)
"""
_SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY, room TEXT NOT NULL, uid TEXT NOT NULL,
    ts INTEGER NOT NULL, nick TEXT NOT NULL, text TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS by_sender ON messages(uid,ts DESC,id DESC);
CREATE INDEX IF NOT EXISTS by_sender_room ON messages(uid,room,ts DESC,id DESC);
CREATE TABLE IF NOT EXISTS xml_imports (digest BLOB PRIMARY KEY, imported INTEGER NOT NULL);
"""
_ID = re.compile(r"[1-9][0-9]{0,19}")


def _xml_row(room, node):
    parts = node.get("p", "").split(",")
    if len(parts) != 8 or not _ID.fullmatch(parts[6]):
        return None
    if not re.fullmatch(r"[1-9][0-9]{12}", parts[4]):
        return None
    if not node.text or len(node.text) > 8192:
        return None
    return room, parts[6], int(parts[4]), node.text, node.get("archived") == "1"


def _xml_rows(stream, checksum=None):
    """Only the recorder's flat <i><chatid>…</chatid><d …>…</d></i> format."""
    parser = ET.XMLPullParser(("start", "end"))
    root = None
    room = ""
    depth = 0
    tail = b""
    while chunk := stream.read(65536):
        if checksum is not None:
            checksum.update(chunk)
        # The recorder writes UTF-8 without document types or user-defined entities.
        if b"\0" in chunk or b"<!DOCTYPE" in tail + chunk:
            raise ValueError("弹幕 XML 仅支持不含 DTD 的 UTF-8 文件")
        tail = chunk[-8:]
        parser.feed(chunk)
        for event, node in parser.read_events():
            if event == "start":
                depth += 1
                if depth == 1:
                    if node.tag != "i":
                        raise ValueError("弹幕 XML 根节点必须为 i")
                    root = node
                elif depth > 2:
                    raise ValueError("弹幕 XML 含非录播姬格式的嵌套节点")
                continue
            depth -= 1
            if node.tag == "chatid":
                number = (node.text or "").strip()
                if room or not _ID.fullmatch(number):
                    raise ValueError("弹幕 XML 的 chatid 重复或不是有效房间号")
                room = number
            elif node.tag == "d":
                if not room:
                    raise ValueError("弹幕 XML 在首条弹幕前缺少 chatid 房间号")
                yield _xml_row(room, node)
            root.clear()
    parser.close()
    if not room:
        raise ValueError("弹幕 XML 缺少 chatid 房间号")


class DanmakuStore:
    def __init__(self, path):
        self.path = Path(path)
        self._lock = threading.Condition()
        self._queue = queue.Queue(maxsize=8192)
        self._thread = None
        self._closed = False
        self._pending = self._dropped = self._settled = 0
        self._error = ""

    def _writer(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=5)
        try:
            # Switching a brand new DB to WAL can report BUSY immediately if
            # the first live batch and XML import both initialise the file.
            try:
                db.executescript(_SCHEMA)
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc):
                    raise
                time.sleep(.05)
                db.executescript(_SCHEMA)
            return db
        except sqlite3.Error:
            db.close()
            raise

    def status(self):
        with self._lock:
            return {"pending": self._pending, "dropped": self._dropped, "error": self._error}

    def enqueue(self, room, uid, ts_ms, nick, text):
        """Never make a recording thread wait for disk access."""
        with self._lock:
            if self._closed:
                return False
            if self._thread is None:
                self._thread = threading.Thread(target=self._write_loop, name="danmaku-db", daemon=True)
                self._thread.start()
            try:
                self._queue.put_nowait((room, uid, ts_ms, nick, text))
            except queue.Full:
                self._dropped += 1
                self._error = "弹幕写入队列已满，新消息未能入库"
                return False
            self._pending += 1
            return True

    def _write_loop(self):
        db = None
        stopping = False
        try:
            while not stopping:
                first = self._queue.get()
                if first is None:
                    break
                batch = [first]
                deadline = time.monotonic() + 0.2
                while len(batch) < _BATCH:
                    try:
                        row = self._queue.get(timeout=max(0, deadline - time.monotonic()))
                    except queue.Empty:
                        break
                    if row is None:
                        stopping = True
                        break
                    batch.append(row)
                error = ""
                try:
                    if db is None:
                        db = self._writer()
                    with db:
                        db.executemany(_INSERT, batch)
                except (OSError, sqlite3.Error, UnicodeError, OverflowError) as exc:
                    error = "弹幕写入失败：" + str(exc)
                    if db:
                        db.close()
                        db = None
                with self._lock:
                    self._pending -= len(batch)
                    self._settled += len(batch)
                    self._lock.notify_all()
                    self._error = error
                    if error:
                        self._dropped += len(batch)
        finally:
            if db:
                db.close()

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            thread = self._thread
        if thread:
            self._queue.put(None)
            thread.join()

    def search(self, uid, room="", start_ms=0, end_ms=0, keyword="", before=None, limit=50, aliases=None):
        result = {"uid": uid, "nick": "", "total": 0, "last": 0, "rooms": [], "items": [], "more": False}
        if not self.path.exists():
            return result
        uri = self.path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")  # A single read snapshot for counts and details.
            name = db.execute("SELECT nick FROM messages WHERE uid=? AND nick!='' "
                              "ORDER BY ts DESC,id DESC LIMIT 1", (uid,)).fetchone()
            result["nick"] = name[0] if name else ""
            where, args = "uid=?", [uid]
            if start_ms:
                where += " AND ts>=?"
                args.append(start_ms)
            if end_ms:
                where += " AND ts<?"
                args.append(end_ms)
            # Old XML sometimes contains a short room number. Resolve it at read
            # time so that learning its real ID also fixes earlier imports.
            aliases = aliases or {}
            groups = db.execute("SELECT room,count(*),max(ts) FROM messages WHERE "
                                + where + " GROUP BY room", args)
            totals = {}
            for key, count, last in groups:
                key = aliases.get(key, key)
                group = totals.setdefault(key, {"room": key, "count": 0, "last": 0})
                group["count"] += count
                group["last"] = max(group["last"], last)
            result["rooms"] = sorted(totals.values(), key=lambda r: (-r["count"], -r["last"], r["room"]))
            result["total"] = sum(r["count"] for r in result["rooms"])
            result["last"] = max((r["last"] for r in result["rooms"]), default=0)
            if room:
                room = aliases.get(room, room)
                keys = [room] + [key for key, target in aliases.items() if target == room]
                where += " AND room IN (" + ",".join("?" for _ in keys) + ")"
                args.extend(keys)
            if keyword:
                where += " AND instr(text,?)>0"
                args.append(keyword)
            if before:
                where += " AND (ts,id)<(?,?)"
                args.extend(before)
            args.append(limit + 1)
            rows = db.execute("SELECT id,room,ts,text,nick FROM messages WHERE "
                              + where + " ORDER BY ts DESC,id DESC LIMIT ?", args).fetchall()
            for row in rows[:limit]:
                result["items"].append(dict(row, room=aliases.get(row["room"], row["room"])))
            result["more"] = len(rows) > limit
        return result

    def import_xml(self, path):
        """Check the complete document first. Commit each batch with its resume position."""
        with open(path, "rb") as stream:
            stat = os.fstat(stream.fileno())
            if stat.st_size > 256 * 1024 * 1024:
                raise ValueError("单个弹幕 XML 超过 256 MiB")
            checksum = hashlib.sha256()
            valid = skipped = 0
            marked = False
            try:
                for row in _xml_rows(stream, checksum):
                    if row is None:
                        skipped += 1
                    else:
                        valid += 1
                        marked = marked or row[-1]
                if not valid:
                    return {"imported": 0, "skipped": skipped, "duplicate": False}
                if marked:
                    # Wait only for messages queued before this finished XML file.
                    with self._lock:
                        target = self._settled + self._pending
                        if not self._lock.wait_for(lambda: self._settled >= target, timeout=10):
                            raise ValueError("还有实时弹幕待写入，请稍后重新导入")
                stream.seek(0)
                with closing(self._writer()) as db:
                    added, processed = self._import_batches(db, stream, stat, checksum.digest(), valid)
                return {"imported": added, "skipped": skipped + processed - added, "duplicate": processed == 0}
            except (ET.ParseError, LookupError, UnicodeError) as exc:
                raise ValueError("弹幕 XML 未写完或格式错误：" + str(exc)) from exc

    def _import_batches(self, db, stream, stat, digest, valid):
        # The key is file content, not path or message text. Identical repeated
        # messages within the same file remain distinct.
        prior = db.execute("SELECT imported FROM xml_imports WHERE digest=?", (digest,)).fetchone()
        done = prior[0] if prior else 0
        if done == valid:
            return 0, 0
        rows = islice((r for r in _xml_rows(stream) if r is not None), done, None)
        added = processed = 0
        while batch := list(islice(rows, _BATCH)):
            current = os.fstat(stream.fileno())
            if current.st_size != stat.st_size or current.st_mtime_ns != stat.st_mtime_ns:
                raise ValueError("弹幕 XML 在导入时发生改变，请等待录制结束")
            with db:
                if not done:
                    db.execute("INSERT OR IGNORE INTO xml_imports VALUES(?,0)", (digest,))
                updated = db.execute("UPDATE xml_imports SET imported=? WHERE digest=? AND imported=?",
                                     (done + len(batch), digest, done))
                if updated.rowcount:
                    added += db.executemany(_INSERT_XML, batch).rowcount
                    processed += len(batch)
            done += len(batch)
        return added, processed
