"""iOS 27 USB backend. Uses the pinned decoder in memory, never starts a VNC listener."""
import asyncio
import base64
import contextlib
import io
from time import monotonic
from PIL import Image
from pymobiledevice3.exceptions import AlreadyMountedError
from pymobiledevice3.lockdown import create_using_usbmux
from pymobiledevice3.remote.rsd_tunnel import PreferredRsdTunnel
from pymobiledevice3.remote.core_device.device_info import DeviceInfoService, select_display
from pymobiledevice3.remote.core_device.display_service import DisplayService
from pymobiledevice3.remote.core_device.hid_service import TOUCHSCREEN_STATE_CONTACT, TOUCHSCREEN_STATE_RELEASE
from pymobiledevice3.remote.core_device.pasteboard_service import PasteboardService
from pymobiledevice3.remote.core_device.screen_capture_service import ScreenCaptureService
from pymobiledevice3.remote.core_device.vnc_server import VncStreamServer, framebuffer_to_display
from pymobiledevice3.services.amfi import AmfiService
from pymobiledevice3.services.cryptexd import fetch_cryptex_ddi
from pymobiledevice3.services.mobile_image_mounter import auto_mount
from pymobiledevice3.usbmux import list_devices
from bridge import PhoneError


async def usb():
    devices = [d for d in await list_devices() if d.is_usb]
    if not devices:
        raise PhoneError("Подключите iPhone кабелем USB и разблокируйте его.")
    if len(devices) != 1:
        raise PhoneError("Оставьте подключённым только один iPhone.")
    return devices[0]


async def prepare(status):
    d = await usb()
    status("Разблокируйте iPhone и подтвердите доверие к ПК.")
    async with await create_using_usbmux(serial=d.serial, connection_type="USB", pair_timeout=45) as ld:
        if not ld.product_type.startswith("iPhone") or int(ld.product_version.split(".")[0]) < 27:
            raise PhoneError("Для прямой трансляции нужен iPhone с iOS 27 или новее.")
        if not await ld.get_developer_mode_status():
            with contextlib.suppress(Exception):
                await AmfiService(ld).reveal_developer_mode_option_in_ui()
            raise PhoneError("На iPhone откройте Настройки → Конфиденциальность и безопасность → Режим разработчика. Включите и подтвердите после перезапуска.")
    status("Подготовка служб iOS. Первая загрузка может занять несколько минут…")
    async with PreferredRsdTunnel(serial=d.serial, autopair=False) as rsd:
        if DisplayService.SERVICE_NAME not in rsd.peer_info["Services"]:
            await asyncio.to_thread(fetch_cryptex_ddi)
            with contextlib.suppress(AlreadyMountedError):
                await auto_mount(rsd)
    return d


def picture(frame, limit=(1200, 1440)):
    bgra, w, h, rotation = frame
    result = Image.frombytes("RGB", (w, h), bgra, "raw", "BGRX")
    result.thumbnail(limit, Image.Resampling.BILINEAR)
    return result


def decode_still(data, rotation):
    with Image.open(io.BytesIO(data)) as raw:
        img = raw.convert("RGB")
    if rotation in (90, -90) and img.height > img.width:
        img = img.rotate(-rotation, expand=True)
    return (img.tobytes("raw", "BGRX"), img.width, img.height, rotation)


def encode_still(frame):
    img = picture(frame)
    buf = io.BytesIO()
    img.save(buf, format="PNG", compress_level=2)
    return img.size, base64.b64encode(buf.getvalue()).decode()


def point(x, y, w, h, rotation):
    if type(x) is not int or type(y) is not int or not (0 <= x < w and 0 <= y < h):
        raise PhoneError(f"Координаты вне кадра {w} × {h}.")
    return tuple(round(v * 65535) for v in framebuffer_to_display(x, y, w, h, rotation))


class Phone:
    def __init__(self, video):
        self.video = video
        self.lock = asyncio.Lock()
        self.geometry = None
        self.capture_lock = asyncio.Lock()
        self.still = None
        self.seen = -1
        self.updated = monotonic()
        self.verified_at = 0.0

    async def capture(self):
        async with self.capture_lock:
            v = self.video
            rotation = v._rotation
            async with asyncio.timeout(5):
                async with ScreenCaptureService(v._rsd) as svc:
                    data = (await svc.capture_screenshot())["image"]
            fresh = await asyncio.to_thread(decode_still, data, rotation)
            if v._rotation != rotation:
                raise PhoneError("Положение телефона изменилось. Запросите новый кадр.")
            if self.seen == v._frames_emitted:
                self.still = fresh
                self.updated = monotonic()
            return fresh

    async def refresh_idle(self):
        errors = 0
        while True:
            await asyncio.sleep(.12)
            if monotonic() - self.updated < (.26 if self.still is not None else .75):
                continue
            if self.capture_lock.locked() or self.lock.locked():
                continue
            try:
                await self.capture()
                errors = 0
            except Exception:
                errors += 1
                if errors >= 3 and monotonic() - self.updated > 2:
                    raise PhoneError("Нет свежего изображения. Разблокируйте iPhone и подключитесь заново.")
                await asyncio.sleep(.65)

    def frame(self):
        v = self.video
        if self.seen != v._frames_emitted:
            self.seen = v._frames_emitted
            self.updated = monotonic()
            self.still = None
        if self.still is not None:
            return self.still
        return (v._latest_frame, v._fb_width, v._fb_height, v._fb_rotation)

    async def gesture(self, start, end, ms):
        v = self.video
        await v._ensure_hid()
        send = v._uhs.send_touchscreen
        sid = v._touch_service_id
        steps = 1 if start == end else max(5, round(ms / 16))
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        x, y = start
        try:
            for i in range(steps):
                x, y = [round(a + (b - a) * i / max(1, steps - 1)) for a, b in zip(start, end)]
                await send(TOUCHSCREEN_STATE_CONTACT, x, y, service_id=sid)
                await asyncio.sleep(max(0, t0 + ms * (i + 1) / steps / 1000 - loop.time()))
        finally:
            await send(TOUCHSCREEN_STATE_RELEASE, x, y, service_id=sid)

    async def keyboard(self, usages):
        v = self.video
        await v._ensure_keyboard()
        send = v._uhs.send_keyboard
        sid = v._kb_service_id
        try:
            if len(usages) > 1:
                await send(sid, usages[:1])
                await asyncio.sleep(.05)
            await send(sid, usages)
            await asyncio.sleep(.07)
        finally:
            await send(sid, ())

    async def perform(self, action, args, local_size=None):
        async with self.lock:
            frame = self.frame()
            if action == "screen":
                self.geometry = None
                fresh = await self.capture()
                size, result = await asyncio.to_thread(encode_still, fresh)
                self.geometry = (*size, fresh[3])
                self.verified_at = monotonic()
                return result
            if action in ("tap", "swipe"):
                if local_size:
                    size = local_size
                elif self.geometry and self.geometry[2] == self.video._rotation and monotonic()-self.verified_at < 45:
                    size = self.geometry
                else:
                    raise PhoneError("Сначала запросите новый кадр через iphone_screen.")
                start = point(args["x"], args["y"], *size)
                end = start if action == "tap" else point(args["end_x"], args["end_y"], *size)
                ms = args["hold_ms" if action == "tap" else "duration_ms"]
                if type(ms) is not int or not (50 if action == "tap" else 100) <= ms <= 2000:
                    raise PhoneError("Недопустимая длительность жеста.")
                await self.gesture(start, end, ms)
            elif action == "key":
                key = args["key"]
                if key == "home":
                    await self.video._ensure_indigo()
                    send = self.video._indigo.send_button
                    try:
                        await send(12, 64, 1)
                        await asyncio.sleep(.07)
                    finally:
                        await send(12, 64, 2)
                else:
                    await self.keyboard(({"backspace": 42, "enter": 40, "escape": 41, "tab": 43}[key],))
            elif action == "paste":
                text = args["text"]
                if not isinstance(text, str) or not 1 <= len(text) <= 1500:
                    raise PhoneError("Введите от 1 до 1500 символов.")
                async with PasteboardService(self.video._rsd) as pb:
                    await pb.set_text(text)
                await asyncio.sleep(.15)
                await self.keyboard((0xE3, 0x19))
            else:
                raise PhoneError("Неизвестная команда.")
            self.geometry = None
            await asyncio.sleep(.3)
            return "Команда передана. Проверьте результат через iphone_screen."


@contextlib.asynccontextmanager
async def stream(device):
    async with PreferredRsdTunnel(serial=device.serial, autopair=False) as rsd:
        v = VncStreamServer(rsd, decoder="av", audio=False, share_clipboard=False)
        v._loop = asyncio.get_running_loop()
        async with DeviceInfoService(rsd) as info:
            v._apply_display(select_display(await info.get_display_info()))
        # A local viewer counts as a subscriber for keyframe recovery.
        subscriber = type("LocalViewer", (), {})()
        subscriber.wants_update = asyncio.Event()
        v._clients.add(subscriber)
        tasks = []
        try:
            await asyncio.wait_for(v._start_video(), 18)
            tasks = [asyncio.create_task(f()) for f in (v._decoder_refresh_loop, v._display_monitor_loop)]
            phone = Phone(v)
            try:
                await asyncio.wait_for(v._ready.wait(), 4)
            except TimeoutError:
                phone.seen = v._frames_emitted
                await phone.capture()
            await v._ensure_hid()
            await asyncio.sleep(.5)
            yield phone
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            with contextlib.suppress(Exception):
                await asyncio.wait_for(v._stop_hid(), 3)
            started = v._video_svc is not None
            with contextlib.suppress(Exception):
                await asyncio.wait_for(v._stop_video(), 4)
            if started:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(DisplayService.stop_all_streams(rsd), 5)
