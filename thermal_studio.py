"""Thermal Studio: control a Tiny Print / "cat" BLE thermal printer from your PC.

Install:  pip install bleak pillow qrcode
Run:      python thermal_studio.py
"""
import asyncio
import threading
from datetime import datetime
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import qrcode
from bleak import BleakClient, BleakScanner
from PIL import Image, ImageDraw, ImageEnhance, ImageFont, ImageGrab, ImageOps, ImageTk

WIDTH = 384  # dots across 58 mm paper
TX = "0000ae01-0000-1000-8000-00805f9b34fb"
RX = "0000ae02-0000-1000-8000-00805f9b34fb"


# name: (quality byte, speed value [higher = slower], delay between packets)
MODES = {"Fast": (0x33, 35, 0.02), "Normal": (0x35, 45, 0.025), "Quality": (0x35, 55, 0.025)}


# ---------------- printer protocol ----------------
def crc8(data):
    c = 0
    for b in data:
        c ^= b
        for _ in range(8):
            c = ((c << 1) ^ 0x07) & 0xFF if c & 0x80 else (c << 1) & 0xFF
    return c


def cmd(code, data):
    data = bytes(data)
    return bytes([0x51, 0x78, code, 0, len(data) & 0xFF, len(data) >> 8]) + data + bytes([crc8(data), 0xFF])


def build_job(img, darkness, mode, feed):
    quality, speed, _ = MODES[mode]
    energy = int(darkness / 100 * 0xFFFF)
    out = bytearray()
    out += cmd(0xA4, [quality])
    out += cmd(0xAF, energy.to_bytes(2, "little"))
    out += cmd(0xBE, [0x01])
    out += cmd(0xBD, [speed])
    out += cmd(0xA6, [0xAA, 0x55, 0x17, 0x38, 0x44, 0x5F, 0x5F, 0x5F, 0x44, 0x38, 0x2C])
    px = img.convert("L").load()
    for y in range(img.height):
        row = bytearray(WIDTH // 8)
        for x in range(WIDTH):
            if px[x, y] < 128:
                row[x // 8] |= 1 << (x % 8)
        out += cmd(0xA2, row)
    out += cmd(0xA6, [0xAA, 0x55, 0x17, 0, 0, 0, 0, 0, 0, 0, 0x17])
    out += cmd(0xA1, feed.to_bytes(2, "little"))
    return bytes(out)


async def send(address, job, delay, progress):
    ready = asyncio.Event()
    ready.set()

    def on_notify(_, d):  # printer asks us to pause when its buffer is full
        if len(d) > 6 and d[2] == 0xAE:
            ready.clear() if d[6] == 0x10 else ready.set()

    async with BleakClient(address) as client:
        await client.start_notify(RX, on_notify)
        size = max(20, min(client.mtu_size - 3, 180))
        for i in range(0, len(job), size):
            await asyncio.wait_for(ready.wait(), 30)
            await client.write_gatt_char(TX, job[i:i + size], response=False)
            await asyncio.sleep(delay)
            progress((i + size) / len(job))
        await asyncio.sleep(2)


# ---------------- rendering ----------------
def load_font(path, size):
    for name in (path, "arial.ttf", "DejaVuSans.ttf", "Arial.ttf"):
        if name:
            try:
                return ImageFont.truetype(name, size)
            except OSError:
                pass
    return ImageFont.load_default(size)


def render_text(text, font, align, banner):
    probe = ImageDraw.Draw(Image.new("L", (1, 1)))
    lines = []
    for para in text.split("\n"):
        line = ""
        for ch in para:
            if not banner and line and probe.textlength(line + ch, font=font) > WIDTH:
                cut = line.rfind(" ")
                if cut > 0:
                    lines.append(line[:cut])
                    line = line[cut + 1:]
                else:
                    lines.append(line)
                    line = ""
            line += ch
        lines.append(line)
    body = "\n".join(lines)
    box = probe.multiline_textbbox((0, 0), body, font=font, align=align)
    w, h = int(box[2] - box[0]) + 1, int(box[3] - box[1]) + 1
    canvas_w = w + 20 if banner else WIDTH
    x = {"left": 0, "center": (canvas_w - w) // 2, "right": canvas_w - w}[align]
    img = Image.new("L", (canvas_w, h + 20), 255)
    ImageDraw.Draw(img).multiline_text((x - box[0], 10 - box[1]), body, font=font, fill=0, align=align)
    if banner:  # print sideways, along the length of the roll
        img = img.rotate(90, expand=True)
        if img.width > WIDTH:
            raise ValueError("Banner text is too tall. Use a smaller font or fewer lines.")
        page = Image.new("L", (WIDTH, img.height), 255)
        page.paste(img, ((WIDTH - img.width) // 2, 0))
        img = page
    return img


# ---------------- interface ----------------
class App:
    def __init__(self, root):
        self.root = root
        root.title("Thermal Studio")
        self.devices, self.image_path, self.font_path = {}, None, None
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()

        self.progress, self.pending = 0.0, None
        left = ttk.Frame(root, padding=12)
        left.pack(side="left", fill="both", expand=True)
        right = ttk.Frame(root, padding=12)
        right.pack(side="right", fill="y")
        ttk.Label(right, text="Live preview").pack(anchor="w", pady=(0, 6))

        top = ttk.Frame(left)
        top.pack(fill="x")
        self.device = ttk.Combobox(top, state="readonly", width=35)
        self.device.pack(side="left", fill="x", expand=True)
        ttk.Button(top, text="Scan", command=self.scan).pack(side="left")

        self.tabs = ttk.Notebook(left)
        self.tabs.pack(fill="both", expand=True, pady=8)
        t, i, q = (ttk.Frame(self.tabs, padding=6) for _ in range(3))
        for frame, name in ((t, "Text"), (i, "Image"), (q, "QR code")):
            self.tabs.add(frame, text=name)

        self.text = tk.Text(t, width=40, height=7, undo=True, wrap="word")
        self.text.pack(fill="both", expand=True)
        row = ttk.Frame(t)
        row.pack(fill="x")
        ttk.Button(row, text="Choose font...", command=self.pick_font).pack(side="left")
        self.align = tk.StringVar(value="left")
        ttk.Combobox(row, textvariable=self.align, values=["left", "center", "right"],
                     state="readonly", width=8).pack(side="left", padx=4)
        self.banner = tk.BooleanVar()
        ttk.Checkbutton(row, text="Sideways banner", variable=self.banner).pack(side="left")
        self.size = self.slider(t, "Font size", 12, 200, 32)
        row = ttk.Frame(t)
        row.pack(fill="x")
        self.checklist, self.negative = tk.BooleanVar(), tk.BooleanVar()
        ttk.Checkbutton(row, text="Checklist", variable=self.checklist).pack(side="left")
        ttk.Checkbutton(row, text="White on black", variable=self.negative).pack(side="left")
        ttk.Button(row, text="Load .txt", command=self.load_text).pack(side="right")

        ttk.Button(i, text="Open image...", command=self.pick_image).pack(anchor="w")
        ttk.Button(i, text="Paste from clipboard", command=self.paste_image).pack(anchor="w")
        self.rotate = self.slider(i, "Rotate (x90°)", 0, 3, 0)
        self.scale = self.slider(i, "Width %", 10, 100, 100)
        self.bright = self.slider(i, "Brightness %", 30, 200, 100)
        self.contrast = self.slider(i, "Contrast %", 30, 250, 100)
        self.dither = tk.BooleanVar(value=True)
        ttk.Checkbutton(i, text="Dither (best for photos)", variable=self.dither).pack(anchor="w")
        self.invert = tk.BooleanVar()
        ttk.Checkbutton(i, text="Invert", variable=self.invert).pack(anchor="w")

        ttk.Label(q, text="Link or text:").pack(anchor="w")
        self.qr = ttk.Entry(q)
        self.qr.pack(fill="x")
        ttk.Label(q, text="Caption under the code:").pack(anchor="w")
        self.caption = ttk.Entry(q)
        self.caption.pack(fill="x")
        ttk.Label(q, text="Wi-Fi name / password:").pack(anchor="w", pady=(10, 0))
        self.ssid, self.password = ttk.Entry(q), ttk.Entry(q)
        self.ssid.pack(fill="x")
        self.password.pack(fill="x")
        ttk.Button(q, text="Make Wi-Fi QR", command=self.wifi).pack(anchor="w")

        row = ttk.Frame(left)
        row.pack(fill="x")
        self.border, self.stamp, self.cutline = tk.BooleanVar(), tk.BooleanVar(), tk.BooleanVar()
        for label, var in (("Border", self.border), ("Date/time", self.stamp), ("Cut line", self.cutline)):
            ttk.Checkbutton(row, text=label, variable=var, command=self.refresh).pack(side="left")
        modes = ttk.Frame(left)
        modes.pack(fill="x", pady=(0, 4))
        self.mode = tk.StringVar(value="Normal")
        for name in MODES:
            ttk.Radiobutton(modes, text=name, value=name, variable=self.mode).pack(side="left", fill="x", expand=True, padx=2)
        self.darkness = self.slider(left, "Darkness %", 10, 100, 100)
        self.feed = self.slider(left, "Feed after print (dots)", 0, 300, 100)
        self.copies = self.slider(left, "Copies", 1, 10, 1)

        self.print_btn = ttk.Button(left, text="PRINT  (Ctrl+Enter)", command=self.print_it)
        self.print_btn.pack(fill="x", pady=(8, 4))
        self.bar = ttk.Progressbar(left, maximum=1.0)
        self.bar.pack(fill="x")
        row = ttk.Frame(left)
        row.pack(fill="x", pady=4)
        ttk.Button(row, text="Save PNG", command=self.save).pack(side="right")
        ttk.Button(row, text="Feed paper", command=self.feed_paper).pack(side="right")
        self.status = ttk.Label(row, text="Turn the printer on, then press Scan.")
        self.status.pack(side="left")

        self.canvas = tk.Canvas(right, width=WIDTH, height=650, bg="#888")
        bar = ttk.Scrollbar(right, command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=bar.set)
        self.canvas.pack(side="left", fill="y")
        bar.pack(side="left", fill="y")

        root.bind("<Control-Return>", lambda e: (self.print_it(), "break")[1])
        self.text.bind("<Control-Return>", lambda e: (self.print_it(), "break")[1])
        self.text.bind("<<Modified>>", self.text_changed)
        self.watch = []
        for entry in (self.qr, self.caption):
            var = tk.StringVar()
            entry.config(textvariable=var)
            var.trace_add("write", self.refresh)
            self.watch.append(var)
        for var in (self.darkness, self.feed):
            var.trace_add("write", self.refresh)
        self.tabs.bind("<<NotebookTabChanged>>", self.refresh)
        for var in (self.align, self.banner, self.size, self.rotate, self.scale,
                    self.bright, self.contrast, self.dither, self.invert, self.checklist, self.negative):
            var.trace_add("write", self.refresh)

    def text_changed(self, _):
        if self.text.edit_modified():
            self.text.edit_modified(False)
            self.refresh()

    def refresh(self, *_):  # redraw shortly after the last change
        if self.pending:
            self.root.after_cancel(self.pending)
        self.pending = self.root.after(250, lambda: self.preview(quiet=True))

    def slider(self, parent, label, lo, hi, start):
        var = tk.IntVar(value=start)
        tk.Scale(parent, label=label, from_=lo, to=hi, variable=var, orient="horizontal").pack(fill="x")
        return var

    def pick_font(self):
        self.font_path = filedialog.askopenfilename(filetypes=[("Fonts", "*.ttf *.otf")]) or self.font_path
        self.refresh()

    def pick_image(self):
        path = filedialog.askopenfilename(filetypes=[("Images", "*.png *.jpg *.jpeg *.bmp *.gif *.webp")])
        if path:
            self.image_path = path
            self.preview()

    def render(self):
        tab = self.tabs.index("current")
        if tab == 0:
            text = self.text.get("1.0", "end-1c")
            if not text.strip():
                raise ValueError("Type some text first.")
            if self.checklist.get():
                text = "\n".join("[ ] " + x for x in text.split("\n") if x.strip())
            img = render_text(text, load_font(self.font_path, self.size.get()), self.align.get(), self.banner.get())
            if self.negative.get():
                img = ImageOps.invert(img)
        elif tab == 1:
            if not self.image_path:
                raise ValueError("Open an image first.")
            src = ImageOps.exif_transpose(Image.open(self.image_path)).convert("RGBA")
            white = Image.new("RGBA", src.size, "white")
            img = Image.alpha_composite(white, src).convert("L").rotate(-90 * self.rotate.get(), expand=True)
            w = WIDTH * self.scale.get() // 100
            img = img.resize((w, max(1, img.height * w // img.width)))
            img = ImageEnhance.Brightness(img).enhance(self.bright.get() / 100)
            img = ImageEnhance.Contrast(img).enhance(self.contrast.get() / 100)
            if self.invert.get():
                img = ImageOps.invert(img)
            page = Image.new("L", (WIDTH, img.height), 255)
            page.paste(img, ((WIDTH - w) // 2, 0))
            img = page
        else:
            if not self.qr.get():
                raise ValueError("Enter a link or text first.")
            img = qrcode.make(self.qr.get()).get_image().convert("L").resize((WIDTH, WIDTH), Image.NEAREST)
            if self.caption.get():
                label = render_text(self.caption.get(), load_font(self.font_path, 30), "center", False)
                page = Image.new("L", (WIDTH, WIDTH + label.height), 255)
                page.paste(img, (0, 0))
                page.paste(label, (0, WIDTH))
                img = page
        img = self.decorate(img)
        if tab == 1 and self.dither.get():
            return img.convert("1")
        return img.point(lambda p: 255 if p > 127 else 0).convert("1")

    def decorate(self, img):
        if self.border.get():
            page = Image.new("L", (WIDTH, img.height + 24), 255)
            page.paste(img.resize((WIDTH - 24, max(1, img.height * (WIDTH - 24) // WIDTH))), (12, 12))
            ImageDraw.Draw(page).rectangle((2, 2, WIDTH - 3, page.height - 3), outline=0, width=4)
            img = page
        extra = (34 if self.stamp.get() else 0) + (20 if self.cutline.get() else 0)
        if extra:
            page = Image.new("L", (WIDTH, img.height + extra), 255)
            page.paste(img, (0, 0))
            draw = ImageDraw.Draw(page)
            if self.stamp.get():
                draw.text((8, img.height + 4), datetime.now().strftime("%d/%m/%Y %H:%M"),
                          font=load_font(None, 22), fill=0)
            if self.cutline.get():
                for x in range(0, WIDTH, 16):
                    draw.line((x, page.height - 6, x + 8, page.height - 6), fill=0, width=2)
            img = page
        return img

    def load_text(self):
        path = filedialog.askopenfilename(filetypes=[("Text", "*.txt")])
        if path:
            with open(path, encoding="utf-8", errors="replace") as f:
                self.text.delete("1.0", "end")
                self.text.insert("1.0", f.read())
            self.refresh()

    def paste_image(self):
        data = ImageGrab.grabclipboard()
        if isinstance(data, Image.Image):
            self.image_path = "clipboard.png"
            data.save(self.image_path)
            self.preview()
        else:
            self.status.config(text="No picture in the clipboard.")

    def wifi(self):
        def esc(v):
            return "".join("\\" + c if c in '\\;,:"' else c for c in v)

        self.qr.delete(0, "end")
        self.qr.insert(0, f"WIFI:T:WPA;S:{esc(self.ssid.get())};P:{esc(self.password.get())};;")
        self.caption.delete(0, "end")
        self.caption.insert(0, f"Wi-Fi: {self.ssid.get()}")
        self.preview()

    def feed_paper(self):
        address = self.devices.get(self.device.get())
        if address:
            job = cmd(0xA1, (100).to_bytes(2, "little"))
            self.run(send(address, job, 0.02, lambda p: None), lambda _: None)

    def preview(self, quiet=False):
        try:
            img = self.render()
        except Exception as e:
            if quiet:
                self.canvas.delete("all")
            else:
                messagebox.showerror("Oops", str(e))
            return None
        shade = int((100 - self.darkness.get()) * 1.8)
        paper = Image.new("L", (WIDTH, img.height + self.feed.get()), 255)
        paper.paste(img.convert("L").point(lambda p: shade if p == 0 else 255), (0, 0))
        self.photo = ImageTk.PhotoImage(paper)
        self.canvas.delete("all")
        self.canvas.create_image(0, 0, image=self.photo, anchor="nw")
        self.canvas.configure(scrollregion=(0, 0, WIDTH, paper.height))
        return img

    def save(self):
        img = self.preview()
        path = img and filedialog.asksaveasfilename(defaultextension=".png")
        if path:
            img.save(path)

    def run(self, coro, done):
        future = asyncio.run_coroutine_threadsafe(coro, self.loop)

        def check():
            self.bar["value"] = self.progress
            if not future.done():
                self.root.after(100, check)
                return
            self.print_btn.config(state="normal")
            if future.exception():
                e = future.exception()
                self.status.config(text=f"Error: {e or type(e).__name__}")
            else:
                done(future.result())
        check()

    def scan(self):
        self.status.config(text="Scanning (6 seconds)...")

        def done(found):
            items = []
            for dev, adv in found.values():
                if dev.name:
                    likely = any("ae30" in u or "af30" in u for u in adv.service_uuids)
                    items.append((not likely, f"{'★ ' if likely else ''}{dev.name} [{dev.address}]", dev.address))
            items.sort()
            self.devices = {label: address for _, label, address in items}
            self.device["values"] = list(self.devices)
            if items:
                self.device.current(0)
            self.status.config(text=f"Found {len(items)} devices. ★ = looks like a printer.")

        self.run(BleakScanner.discover(6, return_adv=True), done)

    def print_it(self):
        if str(self.print_btn["state"]) == "disabled":
            return
        address = self.devices.get(self.device.get())
        if not address:
            self.status.config(text="Press Scan and pick your printer first.")
            return
        img = self.preview()
        if img is None:
            return
        mode, self.progress = self.mode.get(), 0.0
        job = build_job(img, self.darkness.get(), mode, self.feed.get())
        copies = self.copies.get()

        async def all_copies():
            for n in range(copies):
                await send(address, job, MODES[mode][2],
                           lambda p: setattr(self, "progress", min(1.0, (n + p) / copies)))

        self.print_btn.config(state="disabled")
        self.status.config(text="Printing...")
        self.run(all_copies(), lambda _: self.status.config(text="Done."))


if __name__ == "__main__":
    root = tk.Tk()
    App(root)
    root.mainloop()
