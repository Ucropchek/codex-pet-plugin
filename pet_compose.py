"""Reply to the conversation selected in the pet bubble."""
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import shutil
import sqlite3
from contextlib import closing
import subprocess
import threading
import time
import re
from queue import SimpleQueue
from uuid import UUID


def codex_cli(pet_pid):
    # The waiter may start at login with a different PATH from the Codex terminal.
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = wintypes.HANDLE
    handle = kernel.OpenProcess(0x1000, False, pet_pid)
    if handle:
        try:
            family_size = wintypes.UINT(256)
            family = ctypes.create_unicode_buffer(family_size.value)
            packaged = kernel.GetPackageFamilyName(wintypes.HANDLE(handle), ctypes.byref(family_size), family)
            size = wintypes.DWORD(32768)
            image = ctypes.create_unicode_buffer(size.value)
            if (packaged == 0 and family.value.casefold() == "openai.codex_2p2nqsd0c76g0"
                    and kernel.QueryFullProcessImageNameW(wintypes.HANDLE(handle), 0, image, ctypes.byref(size))):
                cli = Path(image.value).parent / "resources" / "codex.exe"
                if cli.is_file():
                    return str(cli)
        finally:
            kernel.CloseHandle(wintypes.HANDLE(handle))
    cli = shutil.which("codex.exe")
    if not cli:
        raise OSError("Не найден Codex CLI.")
    return cli


def session_metadata(path):
    with path.open("rb") as journal:
        record = json.loads(journal.readline(1024 * 1024))
    if record.get("type") != "session_meta":
        raise ValueError("Не удалось определить чат.")
    return record["payload"]


def native_reply(home, thread, window, owner, on_title=None, message=None):
    catalog = home / "sqlite" / "codex.db"
    with closing(sqlite3.connect(catalog.as_uri() + "?mode=ro", uri=True, timeout=0.1)) as db:
        row = db.execute(
            "SELECT display_title FROM local_thread_catalog WHERE thread_id=? AND missing_candidate=0 "
            "AND display_title <> ''", (str(UUID(thread)),)).fetchone()
        if not row:
            return None
        if on_title is not None:
            on_title(row[0])
        matches = db.execute("SELECT DISTINCT thread_id, host_id FROM local_thread_catalog "
                             "WHERE display_title=? AND missing_candidate=0 LIMIT 2", row).fetchall()
        if len(matches) != 1:
            return None
    shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    env = dict(os.environ, PET_BUBBLE_REPLY_TITLE=row[0])
    env.pop("PET_BUBBLE_SEND_TEXT", None)
    if message is not None:
        env["PET_BUBBLE_SEND_TEXT"] = message
    return subprocess.Popen(
        [str(shell), "-NoProfile", "-NonInteractive", "-File", str(Path(__file__).with_name("pet_native_reply.ps1")),
         "-Window", str(window), "-Owner", str(owner)],
        env=env, stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)


def session_home(path):
    # SQLite rejects file://%3F/... generated from Windows extended drive paths.
    raw = str(path)
    if raw.startswith("\\\\?\\") and raw[5:7] == ":\\":
        path = Path(raw[4:])
    return next((d.parent for d in path.parents if d.name == "sessions"), None)


class LocalDelivery:
    """One enqueue, optionally wake the same thread over private stdio."""
    def __init__(self, path, prompt, pid):
        self.events = SimpleQueue()
        self.cancel = threading.Event()
        self.process = None
        self.queued = False
        self.started = False
        self.completed = False
        threading.Thread(target=self._run, args=(path, prompt, pid), daemon=True).start()

    def terminate(self):
        self.cancel.set()
        process = self.process
        if process is not None:
            process.kill()

    def _run(self, path, prompt, pid):
        try:
            meta = session_metadata(path)
            thread = str(UUID(meta["id"]))
            cwd = meta.get("cwd")
            if not cwd or not Path(cwd).is_dir():
                cwd = str(Path.home())
            home = session_home(path)
            env = dict(os.environ)
            if home:
                env["CODEX_HOME"] = str(home)
            cli = codex_cli(pid)
            if self.cancel.is_set():
                raise ValueError("Отправка отменена")
            opts = dict(cwd=cwd, env=env, creationflags=subprocess.CREATE_NO_WINDOW)
            with subprocess.Popen([cli, "queue", "--thread", thread, "--message=" + prompt, "--resume"],
                                  stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, **opts) as proc:
                self.process = proc
                if self.cancel.is_set():
                    proc.kill()
                try:
                    output, err = proc.communicate(timeout=25)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.communicate()
                    raise ValueError("Таймаут. Проверьте очередь перед повтором.") from None
                if proc.returncode:
                    lines = err.decode("utf8", "replace").strip().splitlines()
                    raise ValueError(lines[-1][:160] if lines else "Отправка прервана")
            self.queued = True
            if b"could not resume" not in err.lower() and b"failed to resume" not in err.lower():
                self.events.put(("accepted", ""))
                return
            match = re.search(rb"Queued message ([0-9a-f-]+) for thread ([0-9a-f-]+)", output)
            if not match or match[2].decode() != thread or not home:
                return
            key = match[1].decode()
            def pending():
                db = home / "queue_1.sqlite"
                with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=.3)) as conn:
                    return conn.execute("SELECT 1 FROM queued_items WHERE id=? AND thread_id=?",
                                        (key, thread)).fetchone() is not None
            # Retry only the wake-up when the desktop still owns the writer.
            # Never enqueue the text twice, even if ownership changes mid-request.
            for delay in (0, 2, 6, 16):
                until = time.monotonic() + delay
                while not self.cancel.is_set():
                    if not pending():
                        self.events.put(("accepted", ""))
                        return
                    remaining = until - time.monotonic()
                    if remaining <= 0:
                        break
                    self.cancel.wait(min(1, remaining))
                if self.cancel.is_set():
                    return
                with subprocess.Popen([cli, "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      stderr=subprocess.DEVNULL, **opts) as server:
                    self.process = server
                    timer = threading.Timer(20, server.kill)
                    timer.daemon = True
                    timer.start()
                    lifetime = threading.Timer(1800, server.kill)
                    lifetime.daemon = True
                    lifetime.start()
                    try:
                        busy = self._resume(server, thread, prompt, timer)
                    finally:
                        timer.cancel()
                        lifetime.cancel()
                        try:
                            server.stdin.close()
                        except OSError:
                            pass
                        try:
                            server.wait(timeout=2)
                        except subprocess.TimeoutExpired:
                            server.kill()
                if self.started or not busy:
                    break
                if delay == 0:
                    self.events.put(("busy", "Чат занят. Сообщение в очереди Codex."))
            if not self.started and not self.cancel.is_set() and not pending():
                self.events.put(("accepted", ""))
        except (OSError, ValueError, TypeError, KeyError, AttributeError, sqlite3.Error,
                subprocess.SubprocessError) as exc:
            if not self.queued:
                self.events.put(("failed", str(exc)[:160]))
        finally:
            if self.started and not self.completed:
                self.events.put(("interrupted", "Ответ прерван. Проверьте чат в Codex."))
            self.process = None
            self.events.put(("done", ""))

    def _resume(self, server, thread, prompt, timer):
        def send(data):
            server.stdin.write((json.dumps(data) + "\n").encode())
            server.stdin.flush()
        if self.cancel.is_set():
            return
        send(dict(id=1, method="initialize", params=dict(clientInfo=dict(name="petbubble", version="1"))))
        for line in server.stdout:
            if self.cancel.is_set():
                return
            event = json.loads(line)
            method = event.get("method")
            if "id" in event:
                if method:
                    # Never grant tool approvals on behalf of the user.
                    send(dict(id=event["id"], error=dict(code=-32601, message="Unsupported request")))
                elif "error" in event:
                    return "active writer" in str(event["error"]).lower()
                elif event["id"] == 1:
                    send(dict(method="initialized"))
                    send(dict(id=2, method="thread/resume", params=dict(threadId=thread, excludeTurns=True)))
                elif event["result"]["thread"]["id"] != thread:
                    return
                continue
            params = event.get("params") or {}
            if params.get("threadId") != thread:
                continue
            if method == "turn/started":
                timer.cancel()
            if method == "item/started":
                item = params["item"]
                if item["type"] == "userMessage" and any(c.get("text") == prompt for c in item["content"]):
                    self.started = True
                    self.events.put(("accepted", ""))
            if method == "turn/completed" and self.started:
                self.completed = params["turn"]["status"] == "completed"
                return


def open_cloud_window(thread, x, y, width, height):
    url = "https://chatgpt.com/c/" + str(UUID(thread))
    for variable in ("ProgramFiles(x86)", "ProgramFiles"):
        folder = os.environ.get(variable)
        if folder:
            edge = Path(folder) / "Microsoft/Edge/Application/msedge.exe"
            if edge.is_file():
                subprocess.Popen([str(edge), "--app=" + url, f"--window-position={x},{y}",
                                  f"--window-size={width},{height}"])
                return
    raise OSError("Для мини-окна нужен Microsoft Edge.")
