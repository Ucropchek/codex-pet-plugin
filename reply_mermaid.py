"""Local Mermaid previews rendered on demand with headless Edge."""
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from html import escape
from io import BytesIO
import os
from pathlib import Path
import subprocess
import time
from tempfile import TemporaryDirectory
from threading import Event
import tkinter as tk

from PIL import Image, ImageChops, ImageTk

_worker = ThreadPoolExecutor(max_workers=1)
_closing = Event()


def shutdown():
    _closing.set()
    _worker.shutdown(wait=False, cancel_futures=True)


_library = Path(__file__).resolve().parent / "mermaid_vendor/mermaid.min.js"


@lru_cache(maxsize=8)
def render_diagram(source):
    edge = next((path for key in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA")
                 if (path := Path(os.environ.get(key, "")) / "Microsoft/Edge/Application/msedge.exe").is_file()), None)
    if not edge:
        raise OSError("Edge unavailable")
    with TemporaryDirectory(prefix="pet-mermaid-", ignore_cleanup_errors=True) as tmp:
        folder = Path(tmp)
        page = folder / "diagram.html"
        shot = folder / "diagram.png"
        page.write_text("""<!doctype html><meta charset=utf-8>
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src file: 'unsafe-inline'; style-src 'unsafe-inline'; img-src data:; font-src data:">
<style>*{box-sizing:border-box}body{margin:0;background:#101011}#out{background:#292929;width:fit-content}
svg{display:block;width:auto;height:auto;max-width:1180px!important;max-height:1450px}</style>
<div hidden id="source">""" + escape(source) + """</div><div id="out"></div>
<script src=""" + '"' + _library.as_uri() + '"' + """></script><script>
(async()=>{mermaid.initialize({startOnLoad:false,securityLevel:'strict',theme:'dark',flowchart:{padding:12}});
try{const result=await mermaid.render('diagram',document.querySelector('#source').textContent);
document.querySelector('#out').innerHTML=result.svg;
const svg=document.querySelector('#out svg'), box=svg.viewBox.baseVal;
// Preserve explicit shapes (diamonds, circles, stadiums); round plain rectangular nodes.
for (const node of svg.querySelectorAll('g.node')) {
  for (const rect of node.querySelectorAll(':scope > rect, :scope > g.basic > rect')) {
    if (!parseFloat(rect.getAttribute('rx') || '0')) {
      rect.setAttribute('rx','10'); rect.setAttribute('ry','10');
    }
  }
}
// Edge captions live in foreignObjects independently of the flowchart nodes.
for (const label of svg.querySelectorAll('g.edgeLabel foreignObject')) {
  if (!label.textContent.trim()) continue;
  const bounds=label.getBBox();
  const background=document.createElementNS(svg.namespaceURI,'rect');
  for (const [key,value] of Object.entries({x:bounds.x-6,y:bounds.y-3,
      width:bounds.width+12,height:bounds.height+6,rx:5,ry:5,fill:'#565656'})) {
    background.setAttribute(key,value);
  }
  background.style.setProperty('fill','#565656','important');
  background.style.setProperty('opacity','1','important');
  label.before(background);
  for (const element of label.querySelectorAll('*')) {
    element.style.setProperty('background-color','transparent','important');
  }
}
const scale=Math.min(2,1180/box.width,1450/box.height);
svg.style.width=box.width*scale+'px';svg.style.height=box.height*scale+'px';
document.body.style.borderTop='1px solid #00ff37';
}catch(e){document.body.textContent='';}})()</script>""", encoding="utf8")
        versions = list(edge.parent.glob("*/msedge.exe"))
        engine = max(versions, key=lambda exe: exe.stat().st_mtime) if versions else edge
        with subprocess.Popen([str(engine), "--headless=new", "--disable-gpu", "--disable-extensions",
                        "--disable-background-networking", "--no-first-run", "--hide-scrollbars",
                        "--force-device-scale-factor=1", "--virtual-time-budget=5000",
                        "--window-size=1250,1600", f"--user-data-dir={folder/'profile'}",
                        f"--screenshot={shot}", page.as_uri()],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       creationflags=subprocess.CREATE_NO_WINDOW) as renderer:
            deadline = time.monotonic() + 35
            while renderer.poll() is None:
                if _closing.wait(0.1) or time.monotonic() >= deadline:
                    renderer.kill()
                    raise OSError("Mermaid renderer stopped")
            if renderer.returncode:
                raise OSError("Mermaid rendering failed")
        deadline = time.monotonic() + 10
        while not shot.exists() and time.monotonic() < deadline:
            if _closing.wait(0.1):
                raise OSError("Mermaid renderer stopped")
        with Image.open(shot) as im:
            img = im.convert("RGB")
        if img.getpixel((1,0)) != (0,255,55):
            raise ValueError("Mermaid rendering failed")
        img = img.crop((0,1,img.width,img.height))
        bounds = ImageChops.difference(img, Image.new("RGB", img.size, "#101011")).getbbox()
        if not bounds:
            raise ValueError("Empty diagram")
        stream = BytesIO()
        img.crop(bounds).save(stream, format="PNG")
        return stream.getvalue()


def insert_diagram(widget, source):
    panel = tk.Frame(widget, bg="#292929")
    panel.inline_text = source
    preview = tk.Label(panel, text="Построение диаграммы…", bg="#292929", fg="#cccccc",
                       justify="left")
    preview.grid(row=0, column=0, padx=20, pady=(8, 6))
    widget.window_create("end", window=panel)
    widget.insert("end", "\n")
    future = _worker.submit(render_diagram, source)
    def resize(width):
        if width < 42:
            return
        panel.columnconfigure(0, minsize=width)
        preview.configure(wraplength=width-40)
        if hasattr(panel, "original") and getattr(panel, "image_width", None) != width:
            panel.image_width = width
            im = panel.original.copy()
            im.thumbnail((width-40, 1400), Image.Resampling.LANCZOS)
            preview.picture = ImageTk.PhotoImage(im, master=widget)
            preview.configure(image=preview.picture, text="")
    panel.resize_diagram = resize
    resize(widget.winfo_width()-12)
    def finish():
        if not future.done():
            panel.timer = panel.after(100, finish)
            return
        try:
            with Image.open(BytesIO(future.result())) as im:
                panel.original = im.copy()
            resize(max(100, widget.winfo_width()-12))
            widget.event_generate("<<MediaSized>>", when="tail")
        except (OSError, ValueError, subprocess.SubprocessError):
            preview.configure(text=source, wraplength=max(180, widget.winfo_width()-24))
    panel.timer = panel.after(100, finish)
    def cleanup(event):
        future.cancel()
        panel.after_cancel(panel.timer)
    panel.bind("<Destroy>", cleanup)
