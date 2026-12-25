"""Root helper daemon for U1 flat-print panel wake and stock GUI pause/resume."""
import os
from pathlib import Path
import signal
import socket
import threading

SOCK_PATH = '/run/mkp_panel.sock'
FB = '/dev/fb0'
FBIOBLANK = 0x4611
POWER = Path('/sys/class/backlight/backlight/bl_power')
DRM_STATUS = Path('/sys/class/drm/card0-DPI-1/status')


def wake_display(fb_path=FB, power=POWER, drm_status=DRM_STATUS):
    """Restore DRM connector, unblank framebuffer, and enable panel backlight."""
    import fcntl
    if drm_status.exists():
        try:
            if drm_status.read_text().strip() != 'connected':
                drm_status.write_text('on')
        except OSError:
            pass
    try:
        with open(fb_path, 'r+b', buffering=0) as fb:
            fcntl.ioctl(fb, FBIOBLANK, 0)
    except OSError:
        pass
    try:
        if power.read_text().strip() != '0':
            power.write_text('0')
    except OSError:
        pass


def find_native_gui_pids():
    pids = []
    try:
        for entry in os.listdir('/proc'):
            if not entry.isdigit():
                continue
            try:
                raw = (Path('/proc', entry, 'cmdline').read_bytes()
                       .replace(b'\0', b' ').decode(errors='ignore').strip())
                if raw == '/usr/bin/gui':
                    pids.append(int(entry))
            except (OSError, ValueError):
                continue
    except OSError:
        pass
    return pids


def signal_pids(pids, sig):
    alive = []
    for pid in pids:
        try:
            os.kill(pid, sig)
            alive.append(pid)
        except OSError:
            pass
    return alive


class PanelSessionManager:
    """Tracks held /usr/bin/gui SIGSTOPs and guarantees SIGCONT on disconnect."""

    def __init__(self):
        self._lock = threading.Lock()
        self._paused = []

    def acquire(self):
        with self._lock:
            wake_display()
            if not self._paused:
                self._paused = signal_pids(find_native_gui_pids(), signal.SIGSTOP)
        return b'ok\n'

    def wake(self):
        with self._lock:
            wake_display()
        return b'ok\n'

    def release(self):
        with self._lock:
            paused = self._paused
            self._paused = []
        if paused:
            signal_pids(paused, signal.SIGCONT)
        return b'ok\n'


def handle_client(conn, manager):
    acquired = False
    try:
        buf = b''
        while True:
            chunk = conn.recv(256)
            if not chunk:
                break
            buf += chunk
            while b'\n' in buf:
                line, buf = buf.split(b'\n', 1)
                cmd = line.decode('utf-8', 'ignore').strip()
                if cmd == 'acquire':
                    acquired = True
                    conn.sendall(manager.acquire())
                elif cmd == 'wake':
                    conn.sendall(manager.wake())
                elif cmd == 'release':
                    conn.sendall(manager.release())
                    acquired = False
                else:
                    conn.sendall(b'err\n')
    except OSError:
        pass
    finally:
        if acquired:
            manager.release()
        try:
            conn.close()
        except OSError:
            pass


def serve(sock_path=SOCK_PATH):
    path = Path(sock_path)
    if path.exists():
        path.unlink()
    manager = PanelSessionManager()
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(sock_path)
    os.chmod(sock_path, 0o666)
    srv.listen(4)
    while True:
        conn, _ = srv.accept()
        t = threading.Thread(target=handle_client, args=(conn, manager), daemon=True)
        t.start()


if __name__ == '__main__':
    serve()
