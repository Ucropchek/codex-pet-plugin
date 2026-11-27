import tkinter as tk


class ActionIcon(tk.Canvas):
    def __init__(self, parent, symbol, command, size=32):
        self.size = size
        self.command = command
        super().__init__(parent, width=size, height=size, bg=parent.cget("bg"),
                         highlightthickness=0, bd=0, takefocus=True, cursor="hand2")
        self.set_symbol(symbol)
        self.bind("<ButtonRelease-1>", lambda event: self.command()
                  if 0 <= event.x < size and 0 <= event.y < size else None)
        for key in ("<Return>", "<space>"):
            self.bind(key, lambda _: self.command())
        self.hovered = False
        self.bind("<Enter>", lambda _: self.set_hover(True))
        self.bind("<Leave>", lambda _: self.set_hover(False))

    def set_hover(self, hovered):
        self.hovered = hovered
        self.itemconfigure("ink", fill="#eeeeee" if hovered else "#aaaaae")

    def set_symbol(self, symbol):
        self.delete("all")
        scale = self.size / 32
        def stroke(points, **options):
            self.create_line(*[v * scale for v in points], fill="#eeeeee" if getattr(self, "hovered", False) else "#aaaaae", width=max(1.5,2*scale),
                             capstyle="round", joinstyle="round", tags="ink", **options)
        if symbol == "copy":
            stroke((13,10,13,7,15,5,24,5,26,7,26,16,24,18,22,18))
            stroke((8,11,18,11,20,13,20,23,18,25,8,25,6,23,6,13,8,11))
        elif symbol == "compose":
            stroke((16,7,9,7,6,10,6,23,9,26,22,26,25,23,25,17))
            stroke((12,20,13,15,23,5,27,9,17,19,12,20))
        elif symbol == "speaker":
            stroke((5,13,9,13,15,8,16,8,16,24,15,24,9,20,5,20,5,13))
            stroke((20,12,23,16,20,21), smooth=True)
            stroke((24,9,29,16,24,24), smooth=True)
        elif symbol in ("left", "right"):
            outer, inner = (19,12) if symbol == "left" else (13,20)
            stroke((outer,9,inner,16,outer,23))
        elif symbol == "check":
            stroke((7,16,13,22,25,9))
            self.itemconfigure("ink", fill="#74d693", tags="success")
        else:
            stroke((10,10,22,10,22,22,10,22,10,10))
