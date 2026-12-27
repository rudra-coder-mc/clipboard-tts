"""Filtered kernel evdev listener using select.poll() for exact Super+S chord."""

import glob
import logging
import os
import select
import struct
import threading
import time
from typing import Callable

LOG = logging.getLogger("clipboard-tts")

EVENT_FORMAT = "llHHi"
EVENT_SIZE = struct.calcsize(EVENT_FORMAT)
EV_KEY = 1
KEY_LEFTMETA = 125
KEY_RIGHTMETA = 126
KEY_LEFTSHIFT = 42
KEY_RIGHTSHIFT = 54
KEY_LEFTCTRL = 29
KEY_RIGHTCTRL = 97
KEY_LEFTALT = 56
KEY_RIGHTALT = 100
KEY_S = 31

META_KEYS = {KEY_LEFTMETA, KEY_RIGHTMETA}
OTHER_MOD_KEYS = {
    KEY_LEFTSHIFT,
    KEY_RIGHTSHIFT,
    KEY_LEFTCTRL,
    KEY_RIGHTCTRL,
    KEY_LEFTALT,
    KEY_RIGHTALT,
}


def _discover_keyboard_devices() -> set[str]:
    paths: set[str] = set()
    for pattern in ("/dev/input/by-id/*kbd*", "/dev/input/by-path/*kbd*"):
        for path in glob.glob(pattern):
            try:
                paths.add(os.path.realpath(path))
            except OSError:
                continue
    return paths


class SuperSListener:
    """Watches keyboard evdev nodes and invokes callback on exact Super+S (no other mods)."""

    def __init__(self, on_trigger: Callable[[], None], debounce_s: float = 0.6) -> None:
        self.on_trigger = on_trigger
        self.debounce_s = debounce_s
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="tts-evdev", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()

    def _run(self) -> None:
        last_trigger = 0.0
        last_no_dev_log = 0.0
        last_no_fd_log = 0.0

        while not self._stop_event.is_set():
            dev_paths = _discover_keyboard_devices()
            if not dev_paths:
                now = time.monotonic()
                if now - last_no_dev_log > 60.0:
                    LOG.warning("[evdev] No keyboard devices found under /dev/input/by-{id,path}")
                    last_no_dev_log = now
                self._stop_event.wait(2.0)
                continue

            poller = select.poll()
            fds: dict[int, str] = {}
            open_errors: list[str] = []
            for path in dev_paths:
                try:
                    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
                    poller.register(fd, select.POLLIN | select.POLLERR | select.POLLHUP)
                    fds[fd] = path
                except OSError as exc:
                    open_errors.append(f"{path}: {exc}")

            if not fds:
                now = time.monotonic()
                if now - last_no_fd_log > 60.0:
                    LOG.warning("[evdev] Unable to open any keyboard device: %s", "; ".join(open_errors[:5]))
                    last_no_fd_log = now
                self._stop_event.wait(2.0)
                continue

            meta_down: set[tuple[int, int]] = set()
            other_mod_down: set[tuple[int, int]] = set()
            try:
                while not self._stop_event.is_set():
                    events = poller.poll(1000)
                    need_rescan = False
                    for fd, revents in events:
                        if revents & (select.POLLERR | select.POLLHUP):
                            need_rescan = True
                            break
                        if not (revents & select.POLLIN):
                            continue
                        try:
                            data = os.read(fd, EVENT_SIZE * 16)
                        except OSError:
                            need_rescan = True
                            break
                        now = time.monotonic()
                        offset = 0
                        while offset + EVENT_SIZE <= len(data):
                            _, _, ev_type, code, val = struct.unpack_from(EVENT_FORMAT, data, offset)
                            offset += EVENT_SIZE
                            if ev_type != EV_KEY:
                                continue
                            if code in META_KEYS:
                                if val in (1, 2):
                                    meta_down.add((fd, code))
                                elif val == 0:
                                    meta_down.discard((fd, code))
                            elif code in OTHER_MOD_KEYS:
                                if val in (1, 2):
                                    other_mod_down.add((fd, code))
                                elif val == 0:
                                    other_mod_down.discard((fd, code))
                            elif code == KEY_S and val == 1 and meta_down and not other_mod_down:
                                if now - last_trigger > self.debounce_s:
                                    last_trigger = now
                                    LOG.info("[evdev] Super+S detected")
                                    self.on_trigger()
                    if need_rescan:
                        break
            except OSError as exc:
                LOG.debug("[evdev] Poll loop interrupted: %s", exc)
            finally:
                for fd in list(fds):
                    try:
                        poller.unregister(fd)
                    except (OSError, KeyError):
                        pass
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                if not self._stop_event.is_set():
                    self._stop_event.wait(1.0)
