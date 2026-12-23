"""Foreground USB viewer. Only the local Connect button can grant access."""
import asyncio
import ctypes
import json
import os
import secrets
import sys
import tkinter as tk
from time import monotonic
from PIL import ImageTk
from bridge import PhoneError, STATE

if sys.stdout is None:
    sys.stdout = open(os.devnull, "w")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w")

BG, SURFACE, INK, SOFT, ACCENT = "#0e1728", "#192841", "#f4f7fc", "#a9bdd9", "#69e0c3"


def describe(exc):
    if isinstance(exc, PhoneError):
        return str(exc)
    if isinstance(exc, TimeoutError):
        return "Нет ответа. Разблокируйте iPhone, проверьте кабель и повторите."
    return f"{type(exc).__name__}. Проверьте USB, разблокировку и режим разработчика. Закройте камеру и повторите."


class Window:
    def __init__(self):
        self.root = r = tk.Tk()
        r.title("Экран iPhone  ·  Codex")
        r.geometry("434x" + str(min(880, r.winfo_screenheight() - 115)))
        r.minsize(385, 510)
        r.configure(bg=BG)
        self.running, self.session, self.phone, self.down = True, None, None, None
        self.token = secrets.token_urlsafe(36)
        self.inflight = set()
        self.last = None
        self.size = None
        self.image = None
        r.protocol("WM_DELETE_WINDOW", self.close)
        r.bind("<Escape>", lambda _: self.stop())
        bar = tk.Frame(r, bg=BG)
        bar.pack(fill="x", padx=20, pady=(16, 10))
        tk.Label(bar, text="iPhone", font=("Segoe UI", 17, "bold"), fg=INK, bg=BG).pack(side="left")
        self.badge = tk.Label(bar, text="USB   /   ОЖИДАНИЕ", font=("Segoe UI", 9, "bold"), fg=SOFT, bg=BG)
        self.badge.pack(side="right")
        self.desc = tk.Label(r, text="", bg=BG, fg=SOFT, font=("Segoe UI", 10), wraplength=355, justify="left", anchor="w")
        self.desc.pack(fill="x", padx=22, pady=(0, 12))
        self.status("Подключите разблокированный iPhone по USB и подтвердите доверие к этому компьютеру.")
        buttons = tk.Frame(r, bg=BG)
        buttons.pack(side="bottom", fill="x", padx=20, pady=(14, 18))
        def button(label, fn, color):
            return tk.Button(buttons, text=label, command=fn, relief="flat", borderwidth=0, cursor="hand2",
                             bg=color, fg=BG if color == ACCENT else INK, activebackground=SOFT,
                             padx=12, pady=9, font=("Segoe UI", 11, "bold"))
        self.main = button("Подключить", self.toggle, ACCENT)
        self.main.pack(side="left", expand=True, fill="x")
        self.home = button("Домой", self.go_home, SURFACE)
        self.home.pack(side="right", padx=(10, 0))
        self.home.configure(state="disabled")
        self.canvas = tk.Canvas(r, bg=SURFACE, highlightthickness=0, width=320, height=350)
        self.canvas.pack(fill="both", expand=True, padx=20)
        self.canvas.bind("<Configure>", self.refresh)
        self.canvas.bind("<ButtonPress-1>", self.press)
        self.canvas.bind("<ButtonRelease-1>", self.release)

    def refresh(self, event=None):
        self.last = None
        if self.phone:
            return
        c = self.canvas
        x, y = c.winfo_width() // 2, c.winfo_height() // 2
        c.delete("all")
        c.create_rectangle(x-28, y-110, x+28, y-14, width=3, outline=ACCENT)
        c.create_line(x-9, y-22, x+9, y-22, width=3, fill=ACCENT)
        c.create_text(x, y+20, text="Доступ к экрану закрыт", fill=INK, font=("Segoe UI", 13, "bold"))
        c.create_text(x, y+82, text="После подключения Codex сможет\nполучать снимки и управлять iPhone.\nEsc завершает сеанс.", fill=SOFT,
                      justify="center", font=("Segoe UI", 10))

    def status(self, text):
        self.message = text
        self.desc.configure(text=text)

    def toggle(self):
        if self.session:
            self.stop()
        else:
            self.main.configure(text="Остановить   ·   Esc", bg="#ffad98")
            self.badge.configure(text="USB   /   ПОДКЛЮЧЕНИЕ")
            self.status("Проверяю USB и службы iPhone…")
            self.session = asyncio.create_task(self.connect())

    def close(self):
        self.stop()
        self.running = False

    def clear(self):
        self.phone = self.down = self.image = self.size = None
        self.refresh()
        self.home.configure(state="disabled")
        self.badge.configure(text="USB   /   ОЖИДАНИЕ", fg=SOFT)
        for task in tuple(self.inflight):
            task.cancel()

    def stop(self):
        if self.session and not self.session.cancelling():
            self.clear()
            self.status("Завершаю соединение…")
            self.main.configure(state="disabled")
            self.session.cancel()

    async def connect(self):
        try:
            from phone import prepare, stream, usb
            d = await prepare(self.status)
            self.status("Запускаю трансляцию. Оставьте iPhone разблокированным.")
            async with stream(d) as phone:
                self.phone = phone
                self.badge.configure(text="●   USB   /   CODEX", fg=ACCENT)
                self.home.configure(state="normal")
                self.status("Экран доступен Codex. Щелчок — касание, перетаскивание — свайп.")
                refresh = asyncio.create_task(phone.refresh_idle())
                try:
                    while True:
                        await asyncio.sleep(.8)
                        if refresh.done():
                            await refresh
                        if (await asyncio.wait_for(usb(), 3)).devid != d.devid:
                            raise PhoneError("Соединение прервано. Подключитесь заново.")
                finally:
                    self.clear()
                    refresh.cancel()
                    await asyncio.gather(refresh, return_exceptions=True)
        except asyncio.CancelledError:
            self.status("Сеанс завершён. Чтобы начать снова, нажмите «Подключить».")
        except Exception as e:
            self.status(describe(e))
        finally:
            self.clear()
            self.session = None
            self.main.configure(text="Подключить", state="normal", bg=ACCENT)

    def show(self):
        from phone import picture
        frame = self.phone.frame()
        if self.last is frame[0]:
            return
        c = self.canvas
        w, h = c.winfo_width(), c.winfo_height()
        if min(w, h) < 10:
            return
        img = picture(frame, (w, h))
        self.size = (img.width, img.height, frame[3])
        self.offset = ((w-img.width)//2, (h-img.height)//2)
        self.image = ImageTk.PhotoImage(img)
        c.delete("all")
        c.create_image(*self.offset, anchor="nw", image=self.image)
        self.last = frame[0]

    def press(self, e):
        self.down = None
        if self.phone and self.size:
            x, y = e.x-self.offset[0], e.y-self.offset[1]
            if 0 <= x < self.size[0] and 0 <= y < self.size[1]:
                self.down = (x, y, self.size, monotonic())

    def release(self, e):
        if not self.down or not self.phone:
            return
        x, y, size, t = self.down
        self.down = None
        if size != self.size:
            return
        a, b = e.x-self.offset[0], e.y-self.offset[1]
        a = min(size[0]-1, max(0, a))
        b = min(size[1]-1, max(0, b))
        ms = min(2000, round((monotonic()-t)*1000))
        if abs(a-x)+abs(b-y) < 6:
            self.local("tap", dict(x=x, y=y, hold_ms=max(65,ms)), size)
        else:
            self.local("swipe", dict(x=x, y=y, end_x=a, end_y=b, duration_ms=max(120,ms)), size)

    def go_home(self):
        self.local("key", {"key":"home"})

    def local(self, action, args, size=None):
        async def send():
            try:
                await self.execute(action, args, size)
            except Exception as e:
                self.status(describe(e))
        asyncio.create_task(send())

    async def execute(self, action, args, size=None):
        if action == "status":
            return ("Подключён. " if self.phone else "Нет доступа. ") + self.message
        if action == "stop":
            self.stop()
            return "Доступ закрыт."
        if not self.phone:
            raise PhoneError("Экран недоступен. " + self.message)
        if self.inflight:
            raise PhoneError("Дождитесь окончания предыдущей команды.")
        job = asyncio.current_task()
        self.inflight.add(job)
        try:
            async with asyncio.timeout(10):
                return await self.phone.perform(action, args, size)
        finally:
            self.inflight.discard(job)

    async def client(self, reader, writer):
        try:
            token, action, args = json.loads(await asyncio.wait_for(reader.readline(), 3))
            if not secrets.compare_digest(self.token, token):
                return
            try:
                reply = {"result": await self.execute(action, args)}
            except Exception as e:
                reply = {"error": describe(e)}
            writer.write(json.dumps(reply).encode()+b"\n")
            await writer.drain()
        except (OSError, ValueError, TypeError, TimeoutError):
            pass
        finally:
            writer.close()

    async def run(self):
        async with await asyncio.start_server(self.client, "127.0.0.1", 0, limit=32768) as srv:
            STATE.write_text(json.dumps([srv.sockets[0].getsockname()[1], self.token]), "utf-8")
            try:
                while self.running:
                    self.root.update()
                    if self.phone:
                        self.show()
                    await asyncio.sleep(.025)
            finally:
                STATE.unlink(missing_ok=True)
                self.root.withdraw()
                if self.session:
                    self.stop()
                    await asyncio.gather(self.session, return_exceptions=True)
                self.root.destroy()


if __name__ == "__main__":
    win = ctypes.windll.user32
    win.SetProcessDPIAware()
    existing = win.FindWindowW(None, "Экран iPhone  ·  Codex")
    if existing:
        win.ShowWindow(existing, 9)
        win.SetForegroundWindow(existing)
    else:
        asyncio.run(Window().run())
