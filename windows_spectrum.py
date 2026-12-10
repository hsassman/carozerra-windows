"""A twenty-band spectrum from the default Windows playback endpoint."""

from threading import Event, Thread
from time import monotonic

import numpy as np
import pyaudiowpatch as audio


BAND_COUNT = 20
FFT_SIZE = 4096
BLOCK_SIZE = 1024
SILENCE = (0.0,) * BAND_COUNT


class SpectrumAnalyzer:
    def __init__(self, rate, channels):
        self.channels = channels
        self.samples = np.zeros((FFT_SIZE, channels), dtype=np.float32)
        window = np.hanning(FFT_SIZE)
        self.window = 2 * window[:, None] / window.sum()
        frequencies = np.fft.rfftfreq(FFT_SIZE, 1 / rate)
        edges = np.geomspace(45, min(16000, rate / 2), BAND_COUNT + 1)
        bins = np.searchsorted(frequencies, edges)
        self.bands = [slice(low, max(low + 1, high)) for low, high in zip(bins, bins[1:])]

    def process(self, samples):
        incoming = np.frombuffer(samples, dtype=np.float32).reshape(-1, self.channels)[-FFT_SIZE:]
        size = len(incoming)
        if not size:
            return SILENCE
        self.samples[:-size] = self.samples[size:]
        self.samples[-size:] = incoming
        # Combine the channels after transforming so opposite-phase stereo
        # content still registers instead of cancelling in a mono mix.
        magnitudes = np.abs(np.fft.rfft(self.samples * self.window, axis=0)).max(axis=1)
        bands = np.array([magnitudes[band].max(initial=0) for band in self.bands])
        decibels = 20 * np.log10(np.maximum(bands, 1e-7))
        return tuple(np.nan_to_num(np.clip((decibels + 60) / 48, 0, 1)))


class PlaybackSpectrum:
    def __init__(self):
        self._stop = Event()
        self._latest = (0.0, SILENCE)
        self.failed = False
        self._thread = Thread(target=self._capture, name="Carozerra playback spectrum", daemon=True)
        self._thread.start()

    def levels(self):
        updated, levels = self._latest
        return levels if monotonic() - updated < .2 else SILENCE

    def close(self, wait=False):
        self._stop.set()
        if wait:
            self._thread.join(timeout=1)

    def _capture(self):
        try:
            with audio.PyAudio() as player:
                device = player.get_default_wasapi_loopback()
                channels = device["maxInputChannels"]
                rate = round(device["defaultSampleRate"])
                analyzer = SpectrumAnalyzer(rate, channels)

                def capture(samples, _frames, _time, _flags):
                    if self._stop.is_set():
                        return None, audio.paComplete
                    if samples:
                        self._latest = (monotonic(), analyzer.process(samples))
                    return None, audio.paContinue

                with player.open(
                    format=audio.paFloat32,
                    channels=channels,
                    rate=rate,
                    input=True,
                    input_device_index=device["index"],
                    frames_per_buffer=BLOCK_SIZE,
                    stream_callback=capture,
                ) as stream:
                    while not self._stop.wait(.1):
                        if not stream.is_active():
                            self.failed = True
                            return
        except (OSError, LookupError, ValueError):
            self.failed = True
