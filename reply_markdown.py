"""Markdown & syntax highlighter for tk.Text in Codex Dark style."""
import re
import tkinter as tk
from tkinter import font as tkfont
from action_icon import ActionIcon
from reply_images import IMAGE_MARKUP, insert_image

# Палитра темной темы Codex
PALETTE = {
    "bg": "#1c1c1c",
    "fg": "#e5e5e5",
    "muted": "#8e8e93",
    "code_bg": "#292929",
    "inline_bg": "#2d2d2d",
    "accent": "#60a5fa",
    "kw": "#f49ac3",
    "str": "#77d697",
    "num": "#ffa366",
    "com": "#b5b5b5",
    "fn": "#bd9aff",
}

KEYWORDS = (
    r"\b(?:def|class|return|if|elif|else|for|while|break|continue|import|from|as|"
    r"try|except|finally|raise|with|yield|async|await|lambda|pass|True|False|None|"
    r"int|char|void|float|double|long|short|unsigned|signed|struct|enum|typedef|"
    r"static|const|sizeof|include|define|ifdef|ifndef|endif|NULL|BOOL|DWORD|HANDLE|HWND|"
    r"function|var|let|const|export|default|interface|type|public|private|new|this)\b"
)

TOKEN_RE = re.compile(
    rf"(?P<com>//[^\n]*|#[^\n]*|/\*[\s\S]*?\*/)|"
    rf"(?P<str>\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*')|"
    rf"(?P<kw>{KEYWORDS}|[=+?<>-])|"
    rf"(?P<fn>\b[A-Za-z_]\w*)|"
    rf"(?P<num>\b(?:0x[0-9a-fA-F]+|\d+(?:\.\d+)?)\b)"
)

CODE_SPAN = r"`[^`\n]+`"
INLINE_RE = re.compile(
    rf"{CODE_SPAN}|{IMAGE_MARKUP}|\*\*(?:{CODE_SPAN}|[^*`\n])+\*\*|\*(?:{CODE_SPAN}|[^*`\n])+\*"
)


def setup_tags(widget: tk.Text, base_size: int = 10) -> None:
    ui_font = tkfont.Font(family="Segoe UI", size=base_size)
    bold_font = tkfont.Font(family="Segoe UI", size=base_size, weight="bold")
    italic_font = tkfont.Font(family="Segoe UI", size=base_size, slant="italic")
    h1_font = tkfont.Font(family="Segoe UI", size=base_size + 3, weight="bold")
    h2_font = tkfont.Font(family="Segoe UI", size=base_size + 1, weight="bold")
    code_font = tkfont.Font(family="Consolas", size=base_size)
    lang_font = tkfont.Font(family="Consolas", size=base_size - 1, weight="bold")
    widget._markdown_fonts = (ui_font, bold_font, italic_font, h1_font, h2_font, code_font, lang_font)

    widget.configure(font=ui_font, bg=PALETTE["bg"], fg=PALETTE["fg"])
    widget.tag_configure("h1", font=h1_font, foreground="#ffffff", spacing1=6, spacing3=4)
    widget.tag_configure("h2", font=h2_font, foreground="#f0f0f0", spacing1=5, spacing3=3)
    widget.tag_configure("bold", font=bold_font, foreground="#ffffff")
    widget.tag_configure("italic", font=italic_font)
    widget.tag_configure("bullet", lmargin1=2, lmargin2=20, spacing1=2)
    widget.tag_configure("inline_code", font=code_font, background=PALETTE["inline_bg"], foreground="#f8c555")
    widget.tag_configure("code_header", font=lang_font, background="#262626", foreground=PALETTE["muted"],
                         lmargin1=8, rmargin=8, spacing1=6)
    widget.tag_configure("code_block", font=code_font, background=PALETTE["code_bg"], foreground=PALETTE["fg"],
                         lmargin1=20, lmargin2=20, rmargin=20, spacing3=0)
    for name in ("bullet", "inline_code", "code_block", "code_header"):
        widget.tag_configure(name, lmargincolor=PALETTE["bg"], rmargincolor=PALETTE["bg"])
    for token_tag in ("kw", "str", "num", "com", "fn"):
        widget.tag_configure(f"tok_{token_tag}", foreground=PALETTE[token_tag], font=code_font,
                             background=PALETTE["code_bg"])
    widget.tag_configure("code_block", lmargincolor=PALETTE["code_bg"], rmargincolor=PALETTE["code_bg"])
    widget.tag_configure("tok_com", font=("Consolas", base_size, "italic"))
    widget.bind("<<Copy>>", _copy_selection, add="+")


def _copy_selection(event):
    widget = event.widget
    ranges = widget.tag_ranges("sel")
    if not ranges:
        return
    items = widget.dump(*ranges, text=True, window=True)
    text = "".join(value if kind == "text" else getattr(widget.nametowidget(value), "inline_text", "")
                   for kind, value, _ in items)
    widget.clipboard_clear()
    widget.clipboard_append(text)
    return "break"


def _insert_inline_code(widget, text, tags):
    font = widget._markdown_fonts[5]
    line = font.metrics("linespace")
    text_width = font.measure(text)
    if text_width > line * 9 or "\t" in text:
        # Keep long snippets as regular text so they can wrap across lines.
        widget.insert("end", text, tags + ("inline_code",))
        return
    pad_x = max(4, round(line * 0.24))
    pad_y = max(2, round(line * 0.09))
    width, height = text_width + 2 * pad_x, line + 2 * pad_y
    radius = min(round(height * 0.28), width // 2)
    chip = tk.Canvas(widget, width=width, height=height, bg=PALETTE["bg"], highlightthickness=0, bd=0)
    chip.inline_text = text
    fill = PALETTE["inline_bg"]
    chip.create_rectangle(radius, 0, width-radius, height, fill=fill, outline="")
    chip.create_rectangle(0, radius, width, height-radius, fill=fill, outline="")
    for x in (0, width-2*radius):
        for y in (0, height-2*radius):
            chip.create_oval(x, y, x+2*radius, y+2*radius, fill=fill, outline="")
    chip.create_text(pad_x, height/2, text=text, font=font, fill="#f8c555", anchor="w")
    index = widget.index("end-1c")
    widget.window_create(index, window=chip, align="center")
    for tag in tags:
        widget.tag_add(tag, index, f"{index}+1c")


def _insert_inline(widget: tk.Text, text: str, extra_tags: tuple = ()) -> None:
    pos = 0
    for match in INLINE_RE.finditer(text):
        if match.start() > pos:
            widget.insert("end", text[pos:match.start()], extra_tags)
        token = match.group(0)
        if token.startswith("!["):
            insert_image(widget, token)
        elif token.startswith("`"):
            _insert_inline_code(widget, token[1:-1], extra_tags)
        elif token.startswith("**"):
            _insert_inline(widget, token[2:-2], extra_tags + ("bold",))
        else:
            _insert_inline(widget, token[1:-1], extra_tags + ("italic",))
        pos = match.end()
    if pos < len(text):
        widget.insert("end", text[pos:], extra_tags)


def _insert_code(widget: tk.Text, lang: str, code: str) -> None:
    def cap(top):
        edge = tk.Canvas(widget, height=12, width=max(1,widget.winfo_width()-12),
                         bg=PALETTE["bg"], highlightthickness=0)
        def shape(event):
            edge.delete("all")
            y = 0 if top else event.height-24
            for x in (0,event.width-24):
                edge.create_oval(x,y,x+24,y+24, fill=PALETTE["code_bg"], outline="")
            edge.create_rectangle(0,12 if top else 0,event.width,event.height if top else event.height-12,fill=PALETTE["code_bg"],outline="")
            edge.create_rectangle(12,0,event.width-12,event.height,fill=PALETTE["code_bg"],outline="")
        edge.bind("<Configure>",shape)
        widget.window_create("end",window=edge, stretch=True)
        widget.insert("end","\n")
    header = tk.Canvas(widget, bg=PALETTE["bg"], bd=0, highlightthickness=0,
                       height=30 + 2 * 16, width=max(1, widget.winfo_width()-12))
    def paint_header(event):
        header.delete("surface")
        color = PALETTE["code_bg"]
        w, h = event.width, event.height
        for x in (0, w-24):
            header.create_oval(x, 0, x+24, 24, fill=color, outline="", tags="surface")
        header.create_rectangle(12, 0, w-12, h, fill=color, outline="", tags="surface")
        header.create_rectangle(0, 12, w, h, fill=color, outline="", tags="surface")
        header.create_text(20, h/2, anchor="w", text="</>   " + (lang.upper() if lang.lower()=="sql" else lang.capitalize() or "Код"),
                           fill="#aaaaae", font=("Segoe UI", 11, "bold"), tags="surface")
    header.bind("<Configure>", paint_header)
    def copy_code():
        widget.clipboard_clear()
        widget.clipboard_append(code)
        button.set_symbol("check")
        if button.reset_timer:
            button.after_cancel(button.reset_timer)
        button.reset_timer = button.after(1000, lambda: button.set_symbol("copy"))
    button = ActionIcon(header, "copy", copy_code, size=30)
    button.configure(bg=PALETTE["code_bg"])
    button.reset_timer = None
    button.bind("<Destroy>", lambda _: button.after_cancel(button.reset_timer) if button.reset_timer else None)
    button.place(relx=1, x=-20, rely=0.5, anchor="e")
    widget.window_create("end", window=header, align="center")
    widget.insert("end", "\n")
    if lang.casefold() == "mermaid":
        from reply_mermaid import insert_diagram
        insert_diagram(widget, code)
        cap(False)
        return
    start_index = widget.index("end-1c")
    widget.insert("end", code.rstrip("\n") + "\n", ("code_block",))
    for match in TOKEN_RE.finditer(code):
        kind = match.lastgroup
        if kind:
            s = f"{start_index}+{match.start()}c"
            e = f"{start_index}+{match.end()}c"
            widget.tag_add(f"tok_{kind}", s, e)
    cap(False)


def _cells(line):
    parts = re.split(r"(?<!\\)\|", line.strip())
    if len(parts) == 1:
        return []
    if not parts[0]:
        parts.pop(0)
    if parts and not parts[-1]:
        parts.pop()
    return [part.strip().replace(r"\|", "|") for part in parts]


def _table(widget, rows, alignment):
    grid_color = "#454548"
    frame = tk.Frame(widget, bg=grid_color, borderwidth=0, highlightthickness=1,
                     highlightbackground=grid_color, highlightcolor=grid_color)
    count = len(alignment)
    def resize(width):
        available = max(count, width - 2)
        for col in range(count):
            left = col * available // count
            right = (col+1) * available // count
            frame.columnconfigure(col, minsize=right-left)
    frame.resize_table = resize
    resize(max(60, widget.winfo_width()-12))
    line_height = widget._markdown_fonts[0].metrics("linespace")
    for index, row in enumerate(rows):
        for col, marker in enumerate(alignment):
            bg = PALETTE["code_bg"] if index == 0 else PALETTE["bg"]
            cell = tk.Text(frame, width=1, height=1, wrap="word", bg=bg, fg=PALETTE["fg"],
                           font=widget._markdown_fonts[0], padx=12, pady=8, relief="flat",
                           borderwidth=0, highlightthickness=0, takefocus=False)
            cell.grid(row=index, column=col, sticky="nsew",
                      padx=(int(col > 0), 0), pady=(int(index > 0), 0))
            cell._markdown_fonts = widget._markdown_fonts
            for tag in ("bold", "italic", "inline_code"):
                for option in ("font", "foreground", "background"):
                    value = widget.tag_cget(tag, option)
                    if value:
                        cell.tag_configure(tag, **{option:value})
            _insert_inline(cell, row[col] if col < len(row) else "", ("bold",) if index == 0 else ())
            justify = "center" if marker.startswith(":") and marker.endswith(":") else "right" if marker.endswith(":") else "left"
            cell.tag_configure("alignment", justify=justify)
            cell.tag_add("alignment", "1.0", "end")
            cell.configure(state="disabled")
            def fit(event, text=cell):
                pixels = int(text.tk.call(text, "count", "-update", "-ypixels", "1.0", "end"))
                height = max(1, (pixels+line_height-1)//line_height)
                if int(text.cget("height")) != height:
                    text.configure(height=height)
            cell.bind("<Configure>", fit)
    widget.window_create("end", window=frame)
    widget.insert("end", "\n")


def render_markdown(widget: tk.Text, markdown_text: str) -> None:
    if not getattr(widget, "_resize_headers", False):
        def resize(event):
            for name in widget.window_names():
                child = widget.nametowidget(name)
                if hasattr(child, "resize_diagram"):
                    child.resize_diagram(max(1,event.width-12))
                elif hasattr(child, "resize_table"):
                    child.resize_table(max(1,event.width-12))
                elif not hasattr(child, "inline_text"):
                    child.configure(width=max(1,event.width-12))
        widget.bind("<Configure>", resize, add="+")
        widget._resize_headers = True
    widget.configure(state="normal")
    # Tk deletes embedded windows internally. Explicit destruction also releases
    # Tkinter callback commands, Python widget references and pending timers.
    for child in widget.winfo_children():
        child.destroy()
    widget.delete("1.0", "end")

    parts = re.split(r"(```[^\n]*\n[\s\(\S\)]*?```)", markdown_text)
    for part in parts:
        if part.startswith("```") and part.endswith("```"):
            first_nl = part.find("\n")
            lang = part[3:first_nl].strip()
            body = part[first_nl + 1:-3]
            _insert_code(widget, lang, body)
            continue

        lines = part.splitlines()
        index = 0
        while index < len(lines):
            line = lines[index]
            index += 1
            header = _cells(line)
            if header and index < len(lines):
                markers = _cells(lines[index])
                if len(markers) == len(header) and all(re.fullmatch(r":?-{3,}:?", m) for m in markers):
                    rows = [header]
                    index += 1
                    while index < len(lines) and (row := _cells(lines[index])):
                        rows.append(row)
                        index += 1
                    _table(widget, rows, markers)
                    continue
            stripped = line.lstrip()
            if stripped.startswith("### ") or stripped.startswith("## "):
                clean = stripped.lstrip("#").strip()
                _insert_inline(widget, clean + "\n", ("h2",))
            elif stripped.startswith("# "):
                _insert_inline(widget, stripped[2:].strip() + "\n", ("h1",))
            elif stripped.startswith(("- ", "* ")):
                widget.insert("end", " • ", ("bullet", "bold"))
                _insert_inline(widget, stripped[2:] + "\n", ("bullet",))
            else:
                _insert_inline(widget, line + "\n")

    # Tk already supplies the final newline for the last display line.
    if widget.get("end-2c", "end-1c") == "\n":
        widget.delete("end-2c", "end-1c")
    def forward_wheel(event):
        widget.event_generate("<MouseWheel>", delta=event.delta)
        return "break"

    children = widget.winfo_children()
    while children:
        child = children.pop()
        child.bind("<MouseWheel>", forward_wheel)
        children.extend(child.winfo_children())
    widget.configure(state="disabled")
