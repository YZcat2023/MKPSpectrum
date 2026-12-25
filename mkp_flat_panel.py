"""U1 flat-print dialog. Runs separately; only the Klipper parent can move."""
import array
import json
import mmap
import os
import signal
from pathlib import Path
import socket
import sys
import time

FONT = '/home/lava/resource/font/HarmonyOS_Sans_SC_Regular.ttf'
CONFIG = '/home/lava/printer_data/config/gui_config.json'
INPUT = '/dev/input/event0'
FB = '/dev/fb0'
POWER = Path('/sys/class/backlight/backlight/bl_power')
DRM_STATUS = Path('/sys/class/drm/card0-DPI-1/status')
HELPER_SOCK = '/run/mkp_panel.sock'
FBIOBLANK = 0x4611
DIRECTIONS = ('X-', 'X+', 'Y-', 'Y+', 'Z-', 'Z+')
STEPS = ('10', '1', '0.1')
# Modal dialog owns the complete panel, covering native status and G-code ticker.
TOP = 0
# Half-open pixel rectangles, including the drawn edges.
FOOTER = {'cancel': (10, 265, 132, 314), 'ok': (142, 265, 470, 314)}
FAULT_FOOTER = {'ok': (142, 265, 470, 314)}
KEYS = dict(FOOTER, **{
    'Y+': (101, 86, 194, 126), 'Y-': (101, 174, 194, 214),
    'X-': (9, 130, 99, 170), 'X+': (196, 130, 286, 170),
    # U1 moves the bed, not the gantry. Raising the bed reduces G-code Z.
    'Z-': (304, 86, 470, 147), 'Z+': (304, 153, 470, 214),
    '10': (10, 219, 158, 260), '1': (166, 219, 314, 260),
    '0.1': (322, 219, 470, 260),
})
TEXT = {
    'clear': ('请先清空平台', 'Clear the print bed'),
    'remove': ('请取走物体', 'Remove the object'),
    'clear_body': ('归零和取喷墨头时，平台上不能有物体。', 'Homing and pickup require an empty bed.'),
    'remove_body': ('喷墨已完成。取走物体后才能归还喷墨头。', 'Printing finished. Clear the bed before docking.'),
    'hands': ('确认双手已离开运动区域。', 'Keep your hands clear before continuing.'),
    'clear_ok': ('平台已清空，取喷墨头', 'Bed clear · Pick up head'),
    'remove_ok': ('已取走，归还喷墨头', 'Bed clear · Dock head'),
    'adjust_ok': ('确认高度，开始喷墨', 'Use this height · Print'),
    'adjust': ('放好物体，调节间隙', 'Place object · Set gap'),
    'home': ('请先清空平台', 'Clear the print bed'),
    'home_body': ('喷墨头归位后，设备将归零并移至平台中央。', 'Dock the inkjet head before homing and centering.'),
    'home_ok': ('已清空，归零并居中', 'Home and center'),
    'move': ('移动与调高', 'Move and adjust'),
    'move_ok': ('完成', 'Done'),
    'retry': ('未移动，请重按', 'No move · Try again'),
    'limit': ('已到移动边界', 'Travel limit'),
    'cancel': ('取消', 'Cancel'),
    'fault': ('喷墨头连接失败', 'Inkjet connection failed'),
    'fault_body': ('请检查喷墨头是否开机，连接线是否插好。', 'Check inkjet power and cable.'),
    'fault_hint': ('检查后再点击重试。', 'Check it, then tap Retry.'),
    'fault_ok': ('已开机，重试', 'Retry'),
}


def hit(phase, x, y):
    buttons = KEYS if phase in ('adjust', 'move') else (
        FAULT_FOOTER if phase == 'fault' else FOOTER)
    return next((k for k, (l, t, r, b) in buttons.items() if l <= x < r and t <= y < b), None)


class Gesture:
    """A tap fires on release. Held directions never accumulate pending repeats."""
    def __init__(self, phase):
        self.phase = phase
        self.step = '1'
        self.key = self.contact = None
        self.blocked = True  # require all fingers up before the first press
        self.held = False

    def sample(self, fingers, now, busy=False):
        if not fingers:
            key = self.key
            tap = key and not self.blocked and not self.held and not busy
            self.blocked = self.held = False
            self.key = self.contact = None
            if tap:
                if key in STEPS:
                    self.step = key
                else:
                    return key, float(self.step) if key in DIRECTIONS else 0
            return
        if self.blocked:
            return
        track, x, y = fingers[0]
        key = hit(self.phase, x, y)
        if len(fingers) != 1 or not key or (
                self.contact is not None and (track != self.contact or key != self.key)):
            self.blocked = True
            self.key = None
            return
        if self.contact is None:
            if busy:
                self.blocked = True
                return
            self.contact, self.key, self.started = track, key, now
        if key in DIRECTIONS and now - self.started >= 0.38:
            self.held = True
            if not busy:
                # A 10 mm tap must not become 10 mm of run-on after release.
                distance = {'10': 1.0, '1': 0.5, '0.1': 0.1}[self.step]
                return key, min(distance, 0.3) if key == 'Z-' else distance


def draw_direction(draw, box, key):
    """Draw the arrow geometrically so it doesn't depend on a font's glyphs."""
    l, t, r, b = box
    cx, cy = (l + r) // 2, (t + b) // 2
    dx, dy = {'X-': (-1, 0), 'X+': (1, 0), 'Y+': (0, -1), 'Y-': (0, 1),
              'Z-': (0, -1), 'Z+': (0, 1)}[key]
    if key[0] == 'Z':
        cx -= 21
        line_y = cy - 19 * dy
        draw.rounded_rectangle((cx - 24, line_y - 2, cx + 24, line_y + 2),
                               radius=2, fill='#5ee5cd')
        cy += 5 * dy
    arrow = [(-13, -3), (2, -3), (2, -11), (15, 0), (2, 11), (2, 3), (-13, 3)]
    draw.polygon([(cx + dx*u - dy*v, cy + dy*u + dx*v) for u, v in arrow], fill='#f3f8fd')


def render(phase, xyz, zh, gesture, limit=False, font_path=FONT):
    from PIL import Image, ImageDraw, ImageFont
    image = Image.new('RGB', (480, 320), '#101820')
    draw = ImageDraw.Draw(image)
    fonts = {}
    def tr(k):
        return TEXT[k][0 if zh else 1]

    def label(box, text, size, color='#f3f8fd'):
        l, t, r, b = box
        while True:
            if size not in fonts:
                fonts[size] = ImageFont.truetype(font_path, size)
            font = fonts[size]
            x0, y0, x1, y1 = draw.textbbox((0, 0), text, font=font)
            if x1 - x0 <= r - l - 6 or size <= 12:
                break
            size -= 1
        draw.text(((l+r-x1-x0)//2, (t+b-y1-y0)//2), text, font=font, fill=color)

    moving = phase in ('adjust', 'move')
    if moving:
        title = 'retry' if limit == 'retry' else 'limit' if limit else phase
        label((6, TOP, 267, 85), tr(title), 20,
              '#ffc16a' if limit else '#eaf3fa')
        label((267, TOP, 472, 85), 'Z  %.2f mm' % xyz[2], 22, '#5ee5cd')
        label((100, 128, 195, 149), 'X %.1f' % xyz[0], 16)
        label((100, 150, 195, 172), 'Y %.1f' % xyz[1], 16)
    elif phase == 'fault':
        label((8, 52, 472, 112), tr('fault'), 30, '#ffc16a')
        label((8, 126, 472, 174), tr('fault_body'), 21)
        label((8, 184, 472, 232), tr('fault_hint'), 19, '#ffc16a')
    else:
        label((10, 65, 470, 126), tr(phase), 30, '#5ee5cd')
        label((8, 134, 472, 176), tr(phase+'_body'), 21)
        label((8, 185, 472, 233), tr('hands'), 19, '#ffc16a')
    buttons = KEYS if moving else (FAULT_FOOTER if phase == 'fault' else FOOTER)
    for key, box in buttons.items():
        active = key == gesture.step or key == 'ok'
        color = '#167865' if active else '#304354'
        if key == 'cancel':
            color = '#783e43'
        if key == gesture.key:
            color = '#337da3'
        draw.rounded_rectangle(box, 10, fill=color)
        if key in DIRECTIONS:
            draw_direction(draw, box, key)
            if key[0] == 'Z':
                label((398, box[1], 456, box[3]), 'Z−' if key == 'Z-' else 'Z+', 21)
            continue
        value = key+' mm' if key in STEPS else tr(phase+'_ok' if key == 'ok' else key)
        label(box, value, 20)
    return image


def contacts(fd):
    """Read current type-B slots rather than replaying old touch events."""
    import fcntl
    def slots(code):
        values = array.array('i', [code, 0, 0])
        fcntl.ioctl(fd, 0x800c450a, values, True)  # EVIOCGMTSLOTS(12)
        return values[1:]
    ids = slots(57)
    xs, ys = slots(53), slots(54)
    if ids != slots(57):
        return None
    return [(n, x, y) for n, x, y in zip(ids, xs, ys) if n >= 0]


def _display_ready(power=POWER, drm_status=DRM_STATUS):
    if power.read_text().strip() != '0':
        return False
    try:
        if drm_status.exists() and drm_status.read_text().strip() != 'connected':
            return False
    except OSError:
        pass
    return True


def _helper_request(helper, cmd):
    if helper is None:
        return False
    try:
        helper.sendall(cmd + b'\n')
        return helper.recv(64).startswith(b'ok')
    except OSError:
        return False


def ensure_visible(fb, gesture, power=POWER, drm_status=DRM_STATUS, helper=None):
    """Never use a blind press or a wake touch to jog or confirm a job."""
    if _display_ready(power, drm_status):
        return True
    import fcntl
    gesture.blocked = True
    gesture.contact = gesture.key = None
    # Unblanking fb0 alone does not wake the U1 panel: DRM DPI-1 status and
    # backlight bl_power are root-owned sysfs files, so ask the root helper
    # first and fall back to direct writes when running with privileges.
    if not _helper_request(helper, b'wake'):
        try:
            if drm_status.exists() and drm_status.read_text().strip() != 'connected':
                drm_status.write_text('on')
        except OSError:
            pass
        try:
            power.write_text('0')
        except OSError:
            pass
    fcntl.ioctl(fb, FBIOBLANK, 0)
    return False


def _acquire_panel_session():
    """Ask the root helper to wake the display and SIGSTOP /usr/bin/gui."""
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(2.0)
        sock.connect(HELPER_SOCK)
        if _helper_request(sock, b'acquire'):
            return sock, []
        sock.close()
    except OSError:
        pass
    return None, _pause_native_gui()


def _release_panel_session(helper, paused):
    if helper is not None:
        try:
            _helper_request(helper, b'release')
        finally:
            try:
                helper.close()
            except OSError:
                pass
    if paused:
        _resume_native_gui(paused)


def _pause_native_gui():
    """Temporarily stop the stock GUI framebuffer painter while the modal is up."""
    paused = []
    try:
        for entry in os.listdir('/proc'):
            if not entry.isdigit():
                continue
            try:
                raw = Path('/proc', entry, 'cmdline').read_bytes().replace(b'\0', b' ').decode(errors='ignore').strip()
                if raw == '/usr/bin/gui':
                    pid = int(entry)
                    os.kill(pid, signal.SIGSTOP)
                    paused.append(pid)
            except (OSError, ValueError):
                continue
    except OSError:
        pass
    return paused


def _resume_native_gui(paused):
    for pid in paused:
        try:
            os.kill(pid, signal.SIGCONT)
        except OSError:
            pass


def _screen_owned(channel, helper=None):
    import fcntl
    import numpy as np
    phase, xyz = json.loads(channel.recv(512))
    if phase not in ('clear', 'adjust', 'remove', 'home', 'move', 'fault'):
        raise ValueError('Unknown dialog')
    zh = json.loads(Path(CONFIG).read_text())['system']['language'].lower().startswith('zh')
    gesture = Gesture(phase)
    limit = busy = False
    last = None
    with open(INPUT, 'rb', buffering=0) as touch, open(FB, 'r+b', buffering=0) as fb:
        ensure_visible(fb, gesture, helper=helper)
        if contacts(touch) != []:
            raise RuntimeError('Touch in progress')
        fcntl.ioctl(touch, 0x40044590, 1)  # EVIOCGRAB; automatically released on close
        with mmap.mmap(fb.fileno(), 480*320*4) as mem:
            # Modal full-screen ownership covers ticker/status redraws.
            pixels = np.ndarray((320, 480), dtype='<u4', buffer=mem)[TOP:]
            background = pixels.copy()
            overlay = None
            channel.setblocking(False)
            previous = time.monotonic()
            try:
                while True:
                    try:
                        raw = channel.recv(512)
                        if not raw:
                            return
                        xyz, limit = json.loads(raw)
                        busy = False
                    except BlockingIOError:
                        pass
                    now = time.monotonic()
                    if now - previous > .25:
                        gesture.blocked = True
                    previous = now
                    if not ensure_visible(fb, gesture, helper=helper):
                        time.sleep(.10)
                        continue
                    fingers = contacts(touch)
                    if fingers is None:
                        gesture.blocked = True
                        time.sleep(.01)
                        continue
                    action = gesture.sample(fingers, now, busy)
                    if action:
                        channel.send(json.dumps((now, *action)).encode())
                        busy = True
                    snapshot = (gesture.step, gesture.key, xyz, limit)
                    if overlay is not None:
                        np.copyto(background, pixels, where=pixels != overlay)
                    if last != snapshot:
                        frame = render(phase, xyz, zh, gesture, limit)
                        overlay = np.frombuffer(frame.tobytes('raw', 'BGRX'), '<u4').reshape(320, 480)[TOP:]
                        last = snapshot
                    pixels[:] = overlay
                    time.sleep(0.012)
            finally:
                pixels[:] = background
                del pixels


def screen(channel):
    helper, native_gui = _acquire_panel_session()
    try:
        _screen_owned(channel, helper=helper)
    finally:
        _release_panel_session(helper, native_gui)


if __name__ == '__main__':
    with socket.socket(fileno=int(sys.argv[1])) as channel:
        screen(channel)
