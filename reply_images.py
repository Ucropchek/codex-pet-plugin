"""Inline images from local files and the desktop application's existing cache."""
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from subprocess import SubprocessError
from threading import Event
from pathlib import Path
import ctypes
import stat
import struct
import tkinter as tk
from urllib.parse import parse_qs, unquote, urlsplit

from cloud_chat import _json_body, _reader, _stream, desktop_cache

_image_worker = ThreadPoolExecutor(max_workers=1)

_closing = Event()


def shutdown():
    _closing.set()
    _image_worker.shutdown(wait=False, cancel_futures=True)


IMAGE_MARKUP = r"!\[(?:\\.|[^\]\\])*\]\((?:<[^>]+>|(?:[^()\s]|\([^()]*\))+)\)"


def _cached_image(target, thread):
    cache = desktop_cache()
    if not cache:
        return None
    sandbox = target.startswith("sandbox:")
    path = unquote(target[8:]) if sandbox else ""
    if sandbox and not thread:
        return None
    redirects = []
    images = []
    with _reader(cache / "data_1") as source:
        source.seek(8192)
        while not _closing.is_set() and (block := source.read(65536)):
            # Read ahead for keys crossing a chunk boundary.
            extra = source.read(1024)
            source.seek(-len(extra), 1)
            data = block + extra
            for pos in range(0, len(block)-95, 256):
                state, born, size, long_key = struct.unpack_from("<iqii", data, pos+20)
                if state or long_key or not 0 < size <= 928:
                    continue
                key = data[pos+96:pos+96+size].rsplit(b" ", 1)[-1]
                if not key.startswith(b"https://"):
                    continue
                url = key.decode("ascii", "replace")
                if url == target or (sandbox and "/estuary/content?" in url):
                    images.append((born, url, struct.unpack_from("<4i4I", data, pos+40)))
                elif sandbox and "sandbox_path=" in url:
                    parts = urlsplit(url)
                    query = parse_qs(parts.query)
                    if (parts.hostname == "chatgpt.com" and query.get("sandbox_path") == [path]
                            and query.get("conversation_id") == [thread]):
                        redirects.append((born, struct.unpack_from("<4i4I", data, pos+40)))
    if sandbox:
        if not redirects:
            return None
        _, sizes = max(redirects)
        doc = _json_body(_stream(cache,sizes[4],sizes[0]), _stream(cache,sizes[5],sizes[1]))
        if not isinstance(doc, dict) or not isinstance(doc.get("download_url"), str):
            return None
        target = doc["download_url"]
    expected = urlsplit(target)
    file_id = parse_qs(expected.query).get("id")
    for _, url, sizes in sorted(images, reverse=True):
        candidate = urlsplit(url)
        same_file = (file_id and candidate.hostname == expected.hostname == "chatgpt.com"
                     and candidate.path == expected.path and parse_qs(candidate.query).get("id") == file_id)
        if url == target or same_file:
            if sizes[1]:
                return BytesIO(_stream(cache,sizes[5],sizes[1]))
    return None


def _local_image(target):
    path = Path(target)
    if (not path.is_absolute() or len(path.drive) != 2 or path.drive[1] != ":"
            or ".." in path.parts or ":" in str(path)[2:]
            or path.is_reserved() or ctypes.windll.kernel32.GetDriveTypeW(path.anchor) != 3):
        return None
    for part in (*reversed(path.parents), path):
        info = part.lstat()
        if info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            return None
    return path if stat.S_ISREG(info.st_mode) else None


def _load_frames(target, thread=None):
    from PIL import Image
    if target.startswith(("sandbox:", "https://")):
        source = _cached_image(target, thread)
    else:
        source = _local_image(target)
    if source is None:
        raise ValueError("unavailable")
    with Image.open(source) as image:
        if image.width * image.height > 16000000:
            raise ValueError("oversize")
        frames, delays = [], []
        for index in range(120):
            if _closing.is_set():
                raise ValueError("Image loading stopped")
            try:
                image.seek(index)
            except EOFError:
                break
            frame = image.convert("RGBA")
            frame.thumbnail((440, 300), Image.Resampling.LANCZOS)
            if frames and (index+1)*frame.width*frame.height > 4000000:
                frames, delays = frames[:1], delays[:1]
                break
            frames.append(frame)
            delays.append(max(20, int(image.info.get("duration", 100) or 100)))
    return frames, delays


def insert_image(widget, markup):
    label, target = markup[2:-1].rsplit("](", 1)
    try:
        from PIL import Image, ImageTk
    except ImportError:
        widget.insert("end", label or "Изображение")
        return
    view = tk.Label(widget, text=label or "Изображение", bg=widget.cget("bg"),
                    fg=widget.cget("fg"), bd=0)
    view.inline_text = label
    widget.window_create("end", window=view)
    owner = widget
    while owner is not None and not hasattr(owner, "image_thread"):
        owner = owner.master
    future = _image_worker.submit(_load_frames, target.strip("<>"), getattr(owner, "image_thread", None))
    frames, delays = [], []
    index = 0
    timer = None

    def display():
        nonlocal index, timer, frames, delays
        timer = None
        if not view.winfo_viewable():
            return
        if not future.done():
            timer = view.after(80, display)
            return
        if not frames:
            try:
                frames, delays = future.result()
            except (OSError, ValueError, KeyError, TypeError, RecursionError, SubprocessError,
                    Image.DecompressionBombError):
                return
        if isinstance(frames[index], Image.Image):
            frames[index] = ImageTk.PhotoImage(frames[index], master=view)
        view.configure(image=frames[index], text="")
        if not getattr(view, "size_reported", False):
            view.size_reported = True
            widget.event_generate("<<MediaSized>>", when="tail")
        if len(frames) > 1:
            timer = view.after(delays[index], display)
            index = (index + 1) % len(frames)

    def pause(_):
        nonlocal timer
        if timer is not None:
            view.after_cancel(timer)
            timer = None

    top = view.winfo_toplevel()
    def resume(_):
        if timer is None and view.winfo_viewable():
            display()
    def visibility_changed(_):
        if timer is not None and not view.winfo_viewable():
            pause(None)
    mapped = top.bind("<Map>", resume, add="+")
    unmapped = top.bind("<Unmap>", visibility_changed, add="+")

    def cleanup(event):
        top.unbind("<Map>", mapped)
        top.unbind("<Unmap>", unmapped)
        pause(event)
        future.cancel()

    view.bind("<Destroy>", cleanup)
