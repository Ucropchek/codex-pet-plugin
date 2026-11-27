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
import tempfile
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


def queue_local(path, prompt, pet_pid):
    meta = session_metadata(path)
    thread = str(UUID(meta["id"]))
    errors = tempfile.TemporaryFile()
    try:
        process = subprocess.Popen(
            [codex_cli(pet_pid), "queue", "--thread", thread, "--message=" + prompt, "--resume"],
            cwd=meta["cwd"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=errors,
            creationflags=subprocess.CREATE_NO_WINDOW)
    except BaseException:
        errors.close()
        raise
    return process, errors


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
