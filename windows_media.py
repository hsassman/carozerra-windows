"""Windows audio endpoint controls and current media information."""

import asyncio
import ctypes
from ctypes import wintypes

from pycaw.pycaw import AudioUtilities
from winrt.runtime import ApartmentType, init_apartment, uninit_apartment
from winrt.windows.media.control import GlobalSystemMediaTransportControlsSessionManager


def read_volume():
    device = AudioUtilities.GetSpeakers()
    return round(device.volume_percent) if device is not None else None


def write_volume(percent):
    device = AudioUtilities.GetSpeakers()
    if device is None:
        return False
    device.volume_percent = percent
    return True


async def _current_title():
    manager = await GlobalSystemMediaTransportControlsSessionManager.request_async()
    session = manager.get_current_session()
    if session is None:
        return None
    properties = await session.try_get_media_properties_async()
    return properties.title if properties else None


def read_media_title():
    """Query the session Windows chooses for media controls on a worker thread."""
    async def read():
        return await asyncio.wait_for(_current_title(), timeout=2.0)

    init_apartment(ApartmentType.MULTI_THREADED)
    try:
        title = asyncio.run(read())
        return " ".join(title.split()) if title else None
    except asyncio.CancelledError:
        return None
    finally:
        uninit_apartment()


# The native INPUT union needs its mouse member for alignment and size,
# even when the events only carry keystrokes.
class MouseInput(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG), ("dy", wintypes.LONG), ("data", wintypes.DWORD),
        ("flags", wintypes.DWORD), ("time", wintypes.DWORD), ("extra", ctypes.c_size_t),
    ]


class KeyInput(ctypes.Structure):
    _fields_ = [
        ("key", wintypes.WORD), ("scan", wintypes.WORD), ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD), ("extra", ctypes.c_size_t),
    ]


class InputData(ctypes.Union):
    _fields_ = [("mouse", MouseInput), ("key", KeyInput)]


class Input(ctypes.Structure):
    _fields_ = [("kind", wintypes.DWORD), ("data", InputData)]


_send_input = ctypes.WinDLL("user32", use_last_error=True).SendInput
_send_input.argtypes = (wintypes.UINT, ctypes.POINTER(Input), ctypes.c_int)
_send_input.restype = wintypes.UINT

MEDIA_KEYS = {"previous": 0xB1, "next": 0xB0, "play_pause": 0xB3}
INPUT_KEYBOARD = 1
KEYEVENTF_EXTENDEDKEY = 1
KEYEVENTF_KEYUP = 2


def send_media_key(action):
    key = MEDIA_KEYS[action]
    press = Input(INPUT_KEYBOARD, InputData(key=KeyInput(key, 0, KEYEVENTF_EXTENDEDKEY)))
    release = Input(
        INPUT_KEYBOARD,
        InputData(key=KeyInput(key, 0, KEYEVENTF_EXTENDEDKEY | KEYEVENTF_KEYUP)),
    )
    events = (Input * 2)(press, release)
    return _send_input(len(events), events, ctypes.sizeof(Input)) == len(events)
