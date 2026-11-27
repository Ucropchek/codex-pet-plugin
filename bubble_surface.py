"""The Figma card background, composited separately from the Tk controls."""
import ctypes
import math
from functools import lru_cache
import tkinter as tk

import win32con as wc
import win32gui as gui

FILL_ALPHA = 0.87


_bitmap = ctypes.WinDLL("gdi32", use_last_error=True).CreateBitmap
_bitmap.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_uint, ctypes.c_uint, ctypes.c_void_p)
_bitmap.restype = ctypes.c_void_p


@lru_cache(maxsize=8)
def _corner_coverage(depth, radius, stroke, feather):
    corner = {}
    for dy in range(depth):
        for dx in range(depth):
            u = radius + stroke - dx
            v = radius + stroke - dy
            farthest = math.hypot(max(0, u), max(0, v))
            nearest = math.hypot(max(0, u-1), max(0, v-1))
            if farthest <= radius:
                corner[dx,dy] = (1., 0.)
                continue
            if nearest >= radius + stroke:
                corner[dx,dy] = (0., 0.)
                continue
            inside = outline = 0
            for j in range(16):
                for i in range(16):
                    px = u - (i+.5)/16
                    py = v - (j+.5)/16
                    distance = math.hypot(max(0,px), max(0,py)) + min(0,max(px,py)) - radius
                    if distance <= 0:
                        inside += 1
                    elif distance <= stroke:
                        outline += min(1., (stroke-distance)/feather)
            corner[dx,dy] = (inside/256, outline/256)
    return corner


def surface(width, height, scale):
    # Premultiplied BGRA. Integrate subpixel coverage only along the perimeter.
    stroke = 1.7 * scale
    feather = 1.5 * scale
    radius = max(0, min(25 * scale, min(width, height) / 2 - stroke))
    fill_alpha = FILL_ALPHA
    fill = round(28 * fill_alpha)
    bits = bytearray(bytes((fill, fill, fill, round(255 * fill_alpha))) * width * height)
    depth = min(math.ceil(stroke + radius), width, height)
    diagonal = max(1, width * width + height * height)
    # Mirror coverage across all four corners. The gradient is applied later.
    stroke_depth = math.ceil(stroke)
    corner = _corner_coverage(depth, radius, stroke, feather)
    def feather_integral(distance):
        distance = max(0., distance)
        ramp = min(distance, feather)
        return ramp*ramp/(2*feather) + max(0., distance-feather)

    straight_edge = [
        (1-min(1., stroke-offset),
         feather_integral(min(offset+1, stroke))-feather_integral(offset))
        for offset in range(stroke_depth)
    ]
    for y in range(height):
        dy = min(y, height-1-y)
        band = depth if dy < depth else stroke_depth
        columns = range(width) if dy < stroke_depth else (*range(band), *range(width-band,width))
        for x in columns:
            dx = min(x, width-1-x)
            if dx < depth and dy < depth:
                inside, outline = corner[dx,dy]
            else:
                offset = min(dx,dy)
                if offset >= stroke_depth:
                    continue
                inside, outline = straight_edge[offset]
            if inside == 1:
                continue
            t = ((x+.5)*width + (height-y-.5)*height)/diagonal
            color = round(28*fill_alpha*inside + (70+18*t)*outline)
            at = (y*width+x)*4
            bits[at:at+4] = bytes((color,color,color,round(255*(fill_alpha*inside+outline))))
    return bytes(bits)


def _upload_surface(hwnd, x, y, width, height, pixels):
    if isinstance(pixels, bytearray):
        # CreateBitmap copies the input synchronously. Borrow the Python buffer.
        pixels = (ctypes.c_ubyte * len(pixels)).from_buffer(pixels)
    bitmap = _bitmap(width, height, 1, 32, pixels)
    if not bitmap:
        raise ctypes.WinError(ctypes.get_last_error())
    dc = old = None
    try:
        dc = gui.CreateCompatibleDC(0)
        old = gui.SelectObject(dc, bitmap)
        gui.UpdateLayeredWindow(hwnd, 0, (x, y), (width, height), dc, (0, 0), 0, (0, 0, 255, 1), 2)
    finally:
        if old:
            gui.SelectObject(dc, old)
        if dc:
            gui.DeleteDC(dc)
        gui.DeleteObject(bitmap)


class PillShadow:
    def __init__(self, pill, width, height):
        from PIL import Image, ImageDraw, ImageFilter

        self.pill = pill
        self.pad = 16
        self.width = width + 2*self.pad
        self.height = height + 2*self.pad
        mask = Image.new("L", (self.width, self.height))
        ImageDraw.Draw(mask).rounded_rectangle(
            (self.pad+1, self.pad+5, self.pad+width-2, self.pad+height+2),
            radius=(height-4)//2, fill=122,
        )
        rgba = Image.new("RGBA", mask.size)
        rgba.putalpha(mask.filter(ImageFilter.GaussianBlur(6)))
        self.pixels = rgba.tobytes("raw", "BGRA")
        self.window = tk.Toplevel(pill)
        self.window.withdraw()
        self.window.overrideredirect(True)
        self.window.attributes("-topmost", True)
        self.position = None

    def show(self, position):
        if self.position == position:
            return
        if position is None:
            hwnd = gui.GetAncestor(self.window.winfo_id(), wc.GA_ROOT)
            gui.SetWindowPos(hwnd, 0, 0, 0, 0, 0, wc.SWP_HIDEWINDOW | wc.SWP_NOACTIVATE
                             | wc.SWP_NOZORDER | wc.SWP_NOMOVE | wc.SWP_NOSIZE)
        else:
            x, y = position[0]-self.pad, position[1]-self.pad
            hwnd = gui.GetAncestor(self.window.winfo_id(), wc.GA_ROOT)
            owner = gui.GetAncestor(self.pill.winfo_id(), wc.GA_ROOT)
            if self.position is None:
                flags = gui.GetWindowLong(hwnd, wc.GWL_EXSTYLE)
                gui.SetWindowLong(hwnd, wc.GWL_EXSTYLE,
                                  flags | wc.WS_EX_LAYERED | wc.WS_EX_NOACTIVATE | wc.WS_EX_TRANSPARENT)
                _upload_surface(hwnd, x, y, self.width, self.height, self.pixels)
                gui.SetWindowPos(hwnd, owner, x, y, self.width, self.height,
                                 wc.SWP_NOACTIVATE | wc.SWP_SHOWWINDOW)
            else:
                gui.SetWindowPos(hwnd, owner, x, y, self.width, self.height, wc.SWP_NOACTIVATE)
        self.position = position


class BubbleSurface:
    def __init__(self, root):
        self.root = root
        self.card_inset = 0
        self.back = tk.Toplevel(root)
        self.pointer_cursor = ""
        self.back.withdraw()
        self.back.overrideredirect(True)
        self.back.attributes("-topmost", True)
        self.last = None
        self.base = None
        self.thumb = None
        self.job = None
        root.bind("<Configure>", self.schedule, add="+")
        root.bind("<Map>", self.schedule, add="+")
        root.bind("<Unmap>", self.hide, add="+")
        for event in ("<MouseWheel>", "<ButtonPress-1>", "<ButtonRelease-1>", "<B1-Motion>", "<Button-3>"):
            self.back.bind(event, lambda e, seq=event: self.forward(seq,e))
        self.pressed = None

    def forward(self, seq, e):
        # Windows sends clicks on color-keyed pixels to the background window.
        def target(parent):
            for child in reversed(parent.winfo_children()):
                if child == self.back or isinstance(child,tk.Toplevel) or not child.winfo_ismapped():
                    continue
                x,y = e.x_root-child.winfo_rootx(),e.y_root-child.winfo_rooty()
                if 0 <= x < child.winfo_width() and 0 <= y < child.winfo_height():
                    return target(child)
            return parent
        grabbed = seq in ("<B1-Motion>", "<ButtonRelease-1>")
        if grabbed and self.pressed and self.pressed.winfo_exists() and self.pressed.winfo_ismapped():
            child = self.pressed
        else:
            child = target(self.root)
        if seq == "<ButtonPress-1>":
            self.pressed = child
            self.root.focus_force()
        if seq == "<ButtonRelease-1>":
            self.pressed = None
        opts = dict(x=e.x_root-child.winfo_rootx(),y=e.y_root-child.winfo_rooty())
        if seq == "<MouseWheel>":
            opts["delta"] = e.delta
        child.event_generate(seq, **opts)
        return "break"

    def set_button_cursor(self, hovered):
        cursor = "hand2" if hovered else ""
        if self.pointer_cursor != cursor:
            self.back.configure(cursor=cursor)
            self.pointer_cursor = cursor

    def hide(self, event):
        if event.widget == self.root:
            self.pressed = None
            self.set_button_cursor(False)
            self.back.withdraw()
            self.last = None
            self.base = None

    def set_thumb(self, thumb):
        if thumb != self.thumb:
            self.thumb = thumb
            self.schedule()

    def schedule(self, event=None):
        if (event is None or event.widget == self.root) and self.job is None:
            self.job = self.root.after_idle(self.sync)

    def sync(self):
        self.job = None
        root = self.root
        if not root.winfo_ismapped():
            return
        front = gui.GetAncestor(root.winfo_id(), wc.GA_ROOT)
        x,y,right,bottom = gui.GetWindowRect(front)
        x += self.card_inset
        y += self.card_inset
        w,h = max(1,right-x),max(1,bottom-y)
        scale = root.winfo_fpixels("1i")/96
        size = w,h,scale
        if not self.back.winfo_ismapped():
            self.back.geometry(f"{w}x{h}+{x}+{y}")
            self.back.deiconify()
        hwnd = gui.GetAncestor(self.back.winfo_id(), wc.GA_ROOT)
        flags = gui.GetWindowLong(hwnd,wc.GWL_EXSTYLE)
        if not flags & wc.WS_EX_LAYERED:
            gui.SetWindowLong(hwnd,wc.GWL_EXSTYLE,flags|wc.WS_EX_LAYERED|wc.WS_EX_NOACTIVATE)
        if self.base is None or self.base[0] != size:
            self.base = size, surface(w,h,scale)
        state = size, self.thumb
        if self.last != state:
            pixels = self.base[1]
            if self.thumb:
                pixels = bytearray(pixels)
                left, top, width, height, shade = self.thumb
                radius = min(width, height)/2
                alpha = round(255*FILL_ALPHA)
                color = round(shade*FILL_ALPHA)
                for row in range(max(0,top), min(h,top+height)):
                    for col in range(max(0,left), min(w,left+width)):
                        dx = abs(col+.5-left-width/2) - (width/2-radius)
                        dy = abs(row+.5-top-height/2) - (height/2-radius)
                        coverage = max(0, min(1, radius+.5-math.hypot(max(0,dx),max(0,dy))))
                        if coverage:
                            offset = 4*(row*w+col)
                            channel = round(color*coverage + pixels[offset]*(1-coverage))
                            opacity = round(alpha*coverage + pixels[offset+3]*(1-coverage))
                            pixels[offset:offset+4] = bytes((channel,channel,channel,opacity))
            _upload_surface(hwnd, x, y, w, h, pixels)
            self.last = state
        gui.SetWindowPos(hwnd,front,x,y,w,h,wc.SWP_NOACTIVATE)
