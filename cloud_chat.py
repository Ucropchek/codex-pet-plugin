"""Read the desktop ChatGPT catalog and cached conversation snapshots on Windows."""
import ctypes
from ctypes import wintypes
from contextlib import closing
from dataclasses import dataclass
import hashlib
import json
import msvcrt
import os
from pathlib import Path
import re
import sqlite3
import struct
import subprocess
import time
from uuid import UUID


@dataclass(frozen=True)
class CloudChat:
    host: str
    thread: str


def latest_cloud(home):
    db = home / "sqlite" / "codex.db"
    try:
        with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True, timeout=0.1)) as conn:
            row = conn.execute(
                "SELECT host_id, thread_id, max(source_updated_at, source_recency_at) AS activity "
                "FROM local_thread_catalog WHERE source_kind='chatgpt' AND missing_candidate=0 "
                "ORDER BY activity DESC LIMIT 1"
            ).fetchone()
        if row and str(UUID(row[1])) == row[1]:
            return int(row[2] * 1000), CloudChat(row[0], row[1])
    except (OSError, sqlite3.Error, TypeError, ValueError):
        pass
    return None


def desktop_cache():
    packages = Path.home() / "AppData/Local/Packages"
    for package in packages.glob("OpenAI.Codex_*"):
        cache = package / "LocalCache/Roaming/Codex/web/Codex/Default/Cache/Cache_Data"
        if (cache / "data_1").is_file():
            return cache
    return None


# Chromium keeps these files open with delete sharing.
_kernel = ctypes.WinDLL("kernel32", use_last_error=True)
_open = _kernel.CreateFileW
_open.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                  wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
_open.restype = wintypes.HANDLE


def _reader(path):
    handle = _open(str(path), 0x80000000, 7, None, 3, 0, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except OSError:
        _kernel.CloseHandle(wintypes.HANDLE(handle))
        raise
    return os.fdopen(fd, "rb")


def _stream(cache, addr, size):
    if not addr & 0x80000000 or not 0 < size <= 4 * 1024 * 1024:
        raise ValueError("invalid cache stream")
    kind = (addr >> 28) & 7
    if kind == 0:
        path = cache / f"f_{addr & 0xfffffff:06x}"
        offset = 0
    else:
        block = {2: 256, 3: 1024, 4: 4096}.get(kind)
        if not block or size > block * (1 + ((addr >> 24) & 3)):
            raise ValueError("invalid cache block")
        path = cache / f"data_{(addr >> 16) & 255}"
        offset = 8192 + block * (addr & 65535)
    with _reader(path) as source:
        source.seek(offset)
        data = source.read(size)
    if len(data) != size:
        raise ValueError("incomplete cache stream")
    return data


def _entries(cache, thread):
    urls = {b"https://chatgpt.com/backend-api/" + route + thread.encode("ascii")
            for route in (b"conversation/", b"conversations/")}
    pattern = re.compile(b"|".join(re.escape(url) for url in urls))
    entries = set()
    with _reader(cache / "data_1") as source:
        source.seek(8192)
        # EntryStore records start on 256-byte boundaries. Keys may span four blocks.
        overlap = b""
        while chunk := source.read(65536):
            data = overlap + chunk
            for match in pattern.finditer(data):
                start = match.start() // 256 * 256
                for offset in range(start, max(-1, start - 1024), -256):
                    record = data[offset:offset + 1024]
                    if len(record) < 96:
                        continue
                    state, born, length, long_key = struct.unpack_from("<iqii", record, 20)
                    if state or long_key or not 0 < length <= len(record) - 96:
                        continue
                    key = record[96:96 + length].split(b" ")[-1].split(b"?")[0]
                    if key not in urls:
                        continue
                    entry = (born, struct.unpack_from("<4i4I", record, 40))
                    entries.add(entry)
                    break
            overlap = data[-1024:]
    return entries


def _json_body(headers, body):
    if b"content-encoding:br" in headers.lower().replace(b" ", b""):
        # Use the installed Node decoder only when the cached snapshot changes.
        node = Path(os.environ.get("ProgramW6432", r"C:\Program Files")) / "nodejs/node.exe"
        script = ("process.stdout.write(require('node:zlib').brotliDecompressSync("
                  "require('node:fs').readFileSync(0),{maxOutputLength:16777216}))")
        body = subprocess.run([str(node), "-e", script], input=body, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, check=True, timeout=3,
                              creationflags=subprocess.CREATE_NO_WINDOW).stdout
    return json.loads(body)


def _messages(doc):
    if "mapping" not in doc:
        yield from doc.get("messages", [])
        return
    mapping = doc["mapping"]
    node_id = doc.get("current_node")
    branch = []
    visited = set()
    while node_id in mapping and node_id not in visited:
        visited.add(node_id)
        node = mapping[node_id]
        if node.get("message"):
            branch.append(node["message"])
        node_id = node.get("parent")
    yield from reversed(branch)


def _snapshot(doc, thread, limit):
    if doc.get("conversation_id") != thread:
        return None
    replies = []
    latest = 0
    for msg in _messages(doc):
        content = msg.get("content") or {}
        if ((msg.get("author") or {}).get("role") == "assistant"
                and msg.get("channel") in ("final", None)
                and msg.get("recipient", "all") == "all"
                and not (msg.get("metadata") or {}).get("is_visually_hidden_from_conversation")
                and content.get("content_type") in ("text", "multimodal_text")):
            text = "\n".join(x for x in content.get("parts", []) if isinstance(x, str)).strip()
            if text:
                replies.append(text)
                latest = float(msg.get("create_time") or 0)
    if replies:
        return float(doc.get("update_time") or latest), latest, replies[-limit:]
    return None


class CloudReplies:
    def __init__(self):
        self.cache = desktop_cache()
        self.signature = None
        self.retry_at = 0
        self.decoded = {}

    def read(self, chat, limit, revision):
        if self.cache is None:
            self.cache = desktop_cache()
        if not self.cache:
            return None
        try:
            stamp = (chat, revision, (self.cache / "data_1").stat().st_mtime_ns,
                     (self.cache / "data_2").stat().st_mtime_ns,
                     (self.cache / "data_3").stat().st_mtime_ns)
            now = time.monotonic()
            if stamp == self.signature and now < self.retry_at:
                return None
            entries = _entries(self.cache, chat.thread)
            snapshots = []
            decoded = {}
            for born, sizes in entries:
                try:
                    headers = _stream(self.cache, sizes[4], sizes[0])
                    if not re.search(rb"HTTP/[\d.]+ 200\b", headers):
                        continue
                    body = _stream(self.cache, sizes[5], sizes[1])
                    key = chat, limit, hashlib.sha256(body).digest()
                    snapshot = self.decoded.get(key)
                    if snapshot is None:
                        snapshot = _snapshot(_json_body(headers, body), chat.thread, limit)
                    if snapshot:
                        decoded[key] = snapshot
                        snapshots.append((snapshot, born))
                except (ValueError, OSError, TypeError, AttributeError, subprocess.SubprocessError):
                    continue
            self.decoded = decoded
            self.signature = stamp
            self.retry_at = now + (15 if snapshots else 4)
            if snapshots:
                snapshot, _ = max(snapshots, key=lambda item: (item[0][:2], item[1]))
                return snapshot[2]
        except OSError:
            self.cache = None
        return None
