"""Unit tests for Module 2: Audio native sample rate & Windows loopback."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

from aymashtain.audio.engine import AudioEngine, AudioFrame, bands_to_rgb, rms_to_brightness


def test_find_loopback_prefers_wasapi_stereo_mix_and_skips_wdmks(monkeypatch):
    fake_sd = MagicMock()
    fake_sd.query_hostapis.return_value = [
        {"name": "MME"},
        {"name": "Windows WASAPI"},
        {"name": "Windows WDM-KS"},
    ]
    fake_sd.query_devices.return_value = [
        {"name": "Microphone (USB)", "max_input_channels": 1, "hostapi": 0},
        {"name": "Stereo Mix (Realtek)", "max_input_channels": 2, "hostapi": 2},
        {"name": "Stereo Mix (Realtek)", "max_input_channels": 2, "hostapi": 0},
        {"name": "Stereo Mix (Realtek)", "max_input_channels": 2, "hostapi": 1},
    ]
    eng = AudioEngine()
    monkeypatch.setattr(AudioEngine, "available", staticmethod(lambda: True))
    monkeypatch.setattr(AudioEngine, "_sd", staticmethod(lambda: fake_sd))
    assert eng.find_loopback_input() == 3


def test_find_loopback_matches_voicemeeter_out_when_no_stereo_mix(monkeypatch):
    fake_sd = MagicMock()
    fake_sd.query_hostapis.return_value = [{"name": "Windows WASAPI"}]
    fake_sd.query_devices.return_value = [
        {"name": "Microphone (Nuroum)", "max_input_channels": 2, "hostapi": 0},
        {"name": "Voicemeeter Out B1 (VB-Audio)", "max_input_channels": 2, "hostapi": 0},
    ]
    eng = AudioEngine()
    monkeypatch.setattr(AudioEngine, "available", staticmethod(lambda: True))
    monkeypatch.setattr(AudioEngine, "_sd", staticmethod(lambda: fake_sd))
    assert eng.find_loopback_input() == 1


def test_candidate_samplerates_puts_device_default_first():
    fake_sd = MagicMock()
    fake_sd.query_devices.return_value = {"default_samplerate": 48000.0}
    eng = AudioEngine()
    rates = eng._candidate_samplerates(fake_sd, 5)
    assert rates[0] == 48000
    assert 44100 in rates


def test_open_input_stream_falls_back_on_invalid_samplerate():
    fake_sd = MagicMock()
    fake_sd.query_devices.return_value = {"default_samplerate": 48000.0}
    fake_stream = MagicMock()

    calls = []

    def fake_input_stream(**kwargs):
        calls.append(kwargs["samplerate"])
        if kwargs["samplerate"] == 48000:
            raise RuntimeError("Invalid sample rate")
        return fake_stream

    fake_sd.InputStream.side_effect = fake_input_stream
    eng = AudioEngine()
    eng._open_input_stream(fake_sd, 1, channels=1, callback=lambda *a: None)
    assert calls == [48000, 44100]
    assert eng.sample_rate == 44100
    fake_stream.start.assert_called_once()


def test_rms_to_brightness_silence_returns_zero(monkeypatch):
    """Silence (rms=0) should produce brightness=0 when minimum=0.0."""
    val = rms_to_brightness(0.0, minimum=0.0, gain=1.0)
    assert val == 0.0, f"Expected 0.0 for silence, got {val}"


def test_rms_to_brightness_with_gain(monkeypatch):
    """Gain should amplify the brightness response."""
    # Loud signal
    loud = rms_to_brightness(1.0, minimum=0.0, gain=1.0)
    # Quiet signal
    quiet = rms_to_brightness(0.1, minimum=0.0, gain=1.0)
    assert loud > quiet, f"Expected loud({loud}) > quiet({quiet})"


def test_rms_to_brightness_with_minimum_floor(monkeypatch):
    """Minimum floor should be respected."""
    # With minimum=0.2, brightness should never drop below 0.2
    val = rms_to_brightness(0.0, minimum=0.2, gain=1.0)
    assert val >= 0.2, f"Expected brightness >= 0.2 with minimum=0.2, got {val}"
    # With maximum signal, should still be able to exceed minimum
    val2 = rms_to_brightness(1.0, minimum=0.2, gain=1.0)
    assert val2 > 0.2, f"Expected brightness > 0.2 with loud signal, got {val2}"


def test_audio_frame_analysis_produces_varying_bands():
    """analyse() should produce non-zero, time-varying frames with audio data."""
    import numpy as np
    from unittest.mock import patch

    eng = AudioEngine(sample_rate=22050, block=1024)

    # Generate some test data with moderate audio content
    np.random.seed(42)
    duration = 0.5  # seconds
    n_samples = int(eng.sample_rate * duration)
    # Create a signal with some bass content
    t = np.linspace(0, duration, n_samples, endpoint=False)
    signal = 0.5 * np.sin(2 * np.pi * 100 * t)  # 100 Hz tone + some quiet

    # Push in stereo-like format (2 columns)
    from aymashtain.audio.engine import AudioFrame
    eng._queue.put(signal.reshape(-1, 1))
    frame = eng.analyse()

    # Frame should have reasonable values for the 100Hz tone
    assert frame.bass > 0.0, f"Expected non-zero bass for 100Hz tone, got bass={frame.bass}"
    assert frame.rms > 0.0, f"Expected non-zero RMS, got rms={frame.rms}"
    assert isinstance(frame.beat, bool), f"Expected beat to be bool, got {type(frame.beat)}"


def test_audio_frame_analysis_silence():
    """analyse() with silence input should produce near-zero frame."""
    import numpy as np

    eng = AudioEngine(sample_rate=22050, block=1024)

    # Push silence
    silence = np.zeros((1024, 1), dtype=np.float32)
    eng._queue.put(silence)
    frame = eng.analyse()

    # Silence should produce very small values
    assert frame.rms < 0.01, f"Expected near-zero RMS for silence, got {frame.rms}"
    assert frame.bass < 0.01, f"Expected near-zero bass for silence, got bass={frame.bass}"


def test_bands_to_rgb_all_zero():
    """bands_to_rgb with zero values should return black."""
    frame = AudioFrame(bass=0.0, mid=0.0, treble=0.0)
    rgb = bands_to_rgb(frame)
    assert rgb == (0, 0, 0), f"Expected (0,0,0), got {rgb}"


def test_bands_to_rgb_with_peak():
    """bands_to_rgb should scale channels relative to peak."""
    frame = AudioFrame(bass=0.5, mid=0.3, treble=0.1)
    rgb = bands_to_rgb(frame)
    assert rgb[0] >= rgb[1] >= rgb[2], f"Expected R>=G>=B, got {rgb}"
    # All values should be in 0-255 range
    assert all(0 <= c <= 255 for c in rgb), f"RGB values out of range: {rgb}"


# ---------------------------------------------------------------------------
# T2/T4: the audio → LED reactive pipeline must never go flat again.
#
# 2026-12-19 regression: with Voicemeeter holding the physical render
# endpoint in exclusive mode, every brightness frame was stuck at
# BC050600CD (205/1024 = the old hardcoded 20% Scroll floor) while hue
# crept forward — audio energy never modulated brightness or colour.
# ---------------------------------------------------------------------------


def test_wasapi_vtable_constants_match_windows_sdk():
    """Pin the COM vtable slots verified against Windows SDK 10.0.26100.0
    headers (Audioclient.h / Endpointvolume.h / Mmdeviceapi.h).

    A silent slot change here once fed the pipeline dead audio; these
    constants plus the module comment are the permanent guard.
    """
    from aymashtain.audio import engine as eng_mod

    assert eng_mod._VT_IUNKNOWN_RELEASE == 2
    assert eng_mod._VT_ENUM_AUDIO_ENDPOINTS == 3
    assert eng_mod._VT_COLL_GET_COUNT == 3
    assert eng_mod._VT_COLL_ITEM == 4
    assert eng_mod._VT_DEV_ACTIVATE == 3
    # IAudioMeterInformation Vtbl: GetPeakValue, GetMeteringChannelCount,
    # GetChannelsPeakValues, QueryHardwareSupport. There is NO GetPeakCount
    # on this interface — slot 3 IS GetPeakValue.
    assert eng_mod._VT_METER_GET_PEAK_VALUE == 3
    # IAudioClient Vtbl: Initialize, GetBufferSize, GetStreamLatency,
    # GetCurrentPadding, IsFormatSupported, GetMixFormat, GetDevicePeriod,
    # Start, Stop, Reset, SetEventHandle, GetService.
    assert eng_mod._VT_CLIENT_INITIALIZE == 3
    assert eng_mod._VT_CLIENT_GET_MIX_FORMAT == 8
    assert eng_mod._VT_CLIENT_START == 10
    assert eng_mod._VT_CLIENT_STOP == 11
    assert eng_mod._VT_CLIENT_GET_SERVICE == 14
    # IAudioCaptureClient Vtbl: GetBuffer, ReleaseBuffer, GetNextPacketSize.
    assert eng_mod._VT_CAPTURE_GET_BUFFER == 3
    assert eng_mod._VT_CAPTURE_RELEASE_BUFFER == 4
    assert eng_mod._VT_CAPTURE_GET_NEXT_PACKET_SIZE == 5
    # AUDCLNT constants (AudioSessionTypes.h / Audioclient.h)
    assert eng_mod._AUDCLNT_SHAREMODE_SHARED == 0
    assert eng_mod._AUDCLNT_STREAMFLAGS_LOOPBACK == 0x00020000
    assert eng_mod._AUDCLNT_BUFFERFLAGS_SILENT == 0x2


def _peak_meter_block(sr: int, block: int, peak: float, delta: float = 0.01):
    """Build a block exactly like _WasapiLoopbackStream's peak-meter fallback."""
    import numpy as np

    t = np.arange(block, dtype=np.float32) / float(sr)
    w_bass = np.sin(2.0 * np.pi * 100.0 * t).astype(np.float32)
    w_mid = np.sin(2.0 * np.pi * 800.0 * t).astype(np.float32)
    w_high = np.sin(2.0 * np.pi * 3500.0 * t).astype(np.float32)
    sig = (
        (peak * 0.85 + delta * 1.4) * w_bass
        + (peak * 0.55) * w_mid
        + (peak * 0.35 + delta * 1.1) * w_high
    ).astype(np.float32)
    return sig.reshape(-1, 1)


def test_poll_from_simulated_peak_meter_blocks_varies():
    """Peak-meter fallback blocks with live (non-zero) endpoint peaks must
    make poll() emit real, non-zero, time-varying frames — and the pattern
    layer must turn them into varying brightness, never a flat floor."""
    from aymashtain.ui.tabs.music_tab import pattern_brightness

    sr = 22050
    eng = AudioEngine(sample_rate=sr, block=1024)
    frames = []
    for peak in (0.05, 0.2, 0.5, 0.9, 0.4):
        eng._queue.put(_peak_meter_block(sr, 1024, peak))
        frames.append(eng.poll())

    rmss = [f.rms for f in frames]
    basses = [f.bass for f in frames]
    assert all(r > 0.0 for r in rmss), rmss
    assert max(rmss) - min(rmss) > 0.1, rmss        # clearly time-varying
    assert rmss[3] > rmss[0], rmss                  # louder peak -> louder rms
    assert max(basses) - min(basses) > 1.0, basses
    assert any(f.mid > 0.0 for f in frames)
    assert any(f.treble > 0.0 for f in frames)

    briers = [pattern_brightness("scroll", f, 1.0, 0.15) for f in frames]
    assert max(briers) - min(briers) > 0.2, briers  # brightness responds
    # The old bug pinned everything at exactly 0.2 (BC050600CD).
    assert not all(abs(v - 0.2) < 1e-6 for v in briers), briers


def test_poll_from_simulated_loopback_pcm_blocks_varies():
    """PCM loopback blocks (float32 device-rate, downmixed like the stream
    does) of varying amplitude must produce non-zero, time-varying frames
    in wasapi_loopback mode too — not just the peak-meter fallback."""
    import numpy as np

    sr = 48000
    eng = AudioEngine(sample_rate=sr, block=1024)
    t = np.arange(1024, dtype=np.float32) / float(sr)
    frames = []
    for amp in (0.05, 0.25, 0.6, 0.12):
        stereo = np.stack(
            [amp * np.sin(2 * np.pi * 95 * t), amp * np.sin(2 * np.pi * 95 * t)],
            axis=1,
        ).astype(np.float32)
        mono = stereo.mean(axis=1, dtype=np.float32).reshape(-1, 1)
        eng._queue.put(mono)
        frames.append(eng.poll())

    rmss = [f.rms for f in frames]
    basses = [f.bass for f in frames]
    assert all(r > 0.0 for r in rmss), rmss
    assert rmss[2] > rmss[0] * 3, rmss              # 0.6 vs 0.05 amplitude
    assert max(rmss) - min(rmss) > 0.2, rmss
    assert max(basses) - min(basses) > 1.0, basses
    # silence after loud music must collapse back to the floor
    eng._queue.put(np.zeros((1024, 1), dtype=np.float32))
    quiet = eng.poll()
    assert quiet.rms < 0.01
    assert quiet.bass < 0.01


def test_dead_meter_signal_yields_configured_floor_not_old_20_percent():
    """End-to-end regression for the 2026-12-19 stuck frames: when the
    capture feeds effectively-dead audio (a software peak meter on an
    exclusive-mode endpoint reads a permanent 0.0), poll() frames must map
    to the CONFIGURED floor (audio_min_brightness=15%), never the old
    hardcoded 20% Scroll floor that produced BC050600CD forever."""
    import numpy as np

    from aymashtain.ui.tabs.music_tab import pattern_brightness

    sr = 22050
    eng = AudioEngine(sample_rate=sr, block=1024)
    t = np.arange(1024, dtype=np.float32) / float(sr)
    # garbage-scale "peak" (~1e-45): what a misread/dead meter used to feed
    sig = (1e-45 * np.sin(2 * np.pi * 100 * t)).astype(np.float32)
    eng._queue.put(sig.reshape(-1, 1))
    frame = eng.poll()
    assert frame.rms < 1e-6

    val = pattern_brightness("scroll", frame, 1.0, 0.15)
    assert abs(val - 0.15) < 1e-9, val
    # definitively not the old 0xCD floor (205/1024 = 0.2002)
    assert abs(val - 205 / 1024) > 0.04, val


def test_pattern_brightness_varies_and_honours_floor():
    """Every reactive pattern must span floor..full with real frames and
    never sit on a constant value."""
    from aymashtain.ui.tabs.music_tab import pattern_brightness

    silence = AudioFrame()
    quiet = AudioFrame(bass=3.0, mid=1.0, treble=0.5, rms=0.03)
    loud = AudioFrame(bass=35.0, mid=4.0, treble=2.0, rms=0.5)
    minimum = 0.15

    for key in ("spectrum", "pulse", "scroll"):
        vals = [
            pattern_brightness(key, f, 1.0, minimum)
            for f in (silence, quiet, loud, quiet, silence)
        ]
        assert all(minimum - 1e-9 <= v <= 1.0 for v in vals), (key, vals)
        assert abs(vals[0] - minimum) < 1e-9, (key, vals)   # silence -> floor
        assert vals[2] > 0.8, (key, vals)                   # loud -> near full
        assert max(vals) - min(vals) > 0.4, (key, vals)     # time-varying
        # regression: the old Scroll formula pinned silence at exactly 0.2
        assert not any(abs(v - 205 / 1024) < 0.005 for v in vals), (key, vals)


def test_pattern_brightness_beat_kick():
    """A detected beat must actually modulate brightness (beat was ignored
    by every pattern before this fix)."""
    from aymashtain.ui.tabs.music_tab import pattern_brightness

    base = AudioFrame(bass=6.0, mid=2.0, treble=1.0, rms=0.06)
    hit = AudioFrame(bass=6.0, mid=2.0, treble=1.0, rms=0.06, beat=True)
    for key in ("spectrum", "pulse", "scroll"):
        without = pattern_brightness(key, base, 1.0, 0.15)
        with_beat = pattern_brightness(key, hit, 1.0, 0.15)
        assert with_beat > without, (key, without, with_beat)
        assert with_beat <= 1.0


def test_music_tab_tick_sends_varying_brightness_to_ble():
    """Full MusicTab._tick integration: simulated audio blocks must reach
    ctx.ble.set_color as varying brightness values (not a constant floor),
    and the status label must show live RMS + the capture mode."""
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    import numpy as np
    from PySide6.QtWidgets import QApplication

    from aymashtain.config import Settings
    from aymashtain.ui.tabs.music_tab import MusicTab, PatternState

    _app = QApplication.instance() or QApplication([])

    settings = Settings()
    settings.save = MagicMock()  # never touch the real config file
    loop = asyncio.new_event_loop()
    ble = MagicMock()
    ble.set_color = AsyncMock(return_value=1)
    ble.connected_addresses = MagicMock(return_value=[])
    ctx = SimpleNamespace(
        settings=settings,
        ble=ble,
        log=lambda *a, **k: None,
        run=lambda coro: loop.create_task(coro),
        resolve_targets=lambda: None,
    )

    tab = MusicTab(ctx)
    try:
        tab._active_pattern = PatternState(
            key="scroll", name="Scroll (flowing)", source="system_loopback"
        )
        tab._capture_mode = "wasapi_peak_meter"
        tab.engine.sample_rate = 22050
        sr = 22050
        t = np.arange(1024, dtype=np.float32) / float(sr)
        for amp in (0.02, 0.15, 0.4, 0.8, 0.3, 0.05):
            sig = (
                amp * np.sin(2 * np.pi * 110 * t)
                + 0.3 * amp * np.sin(2 * np.pi * 900 * t)
            ).astype(np.float32)
            tab.engine._queue.put(sig.reshape(-1, 1))
            tab._tick()
            loop.run_until_complete(asyncio.sleep(0.01))

        brightness_values = [call.args[3] for call in ble.set_color.call_args_list]
        assert len(brightness_values) >= 5, brightness_values
        assert all(0.0 <= v <= 1.0 for v in brightness_values), brightness_values
        # dynamic range: quiet vs loud ticks must differ clearly
        assert max(brightness_values) - min(brightness_values) > 0.3, brightness_values
        # regression: never pinned at the old 20% floor (205/1024)
        assert not all(
            abs(v - 205 / 1024) < 0.01 for v in brightness_values
        ), brightness_values
        # colour frames also vary (scroll hue flows with the music)
        colours = {(call.args[0], call.args[1], call.args[2]) for call in ble.set_color.call_args_list}
        assert len(colours) > 1

        # status label shows live RMS and the active capture mode
        text = tab.lbl_state.text()
        assert "RMS" in text, text
        assert "Capture:" in text, text
        assert "wasapi_peak_meter" in text, text
    finally:
        tab.shutdown()
        loop.close()
        asyncio.set_event_loop(None)


def test_pattern_brightness_silent_loud_beat_sequence_varies():
    """Brightness must move across a silent -> loud -> beat -> silent frame
    sequence for every reactive pattern, and pin exactly to the floor on
    both silence frames (constant on silence)."""
    from aymashtain.ui.tabs.music_tab import pattern_brightness

    silence = AudioFrame()
    loud = AudioFrame(bass=12.0, mid=4.0, treble=2.0, rms=0.08)
    beat = AudioFrame(bass=12.0, mid=4.0, treble=2.0, rms=0.08, beat=True)
    minimum = 0.15

    for key in ("spectrum", "pulse", "scroll"):
        vals = [
            pattern_brightness(key, f, 1.0, minimum)
            for f in (silence, loud, beat, silence)
        ]
        assert vals[0] == minimum, (key, vals)     # constant on silence
        assert vals[3] == minimum, (key, vals)     # constant on silence
        assert max(vals) - min(vals) > 0.6, (key, vals)  # varies loud vs silent
        assert vals[2] > vals[1], (key, vals)      # beat kick raises brightness
        assert all(minimum - 1e-9 <= v <= 1.0 for v in vals), (key, vals)


def test_rms_to_brightness_varies_with_rms_and_floor_on_silence():
    """rms_to_brightness must rise with rms, honour gain, and stay pinned
    exactly at minimum for silence-level input."""
    # Silence -> exactly the floor, for any gain.
    for gain in (0.5, 1.0, 2.0):
        assert rms_to_brightness(0.0, minimum=0.15, gain=gain) == 0.15
    # Rising rms -> rising brightness within [minimum, 1.0].
    low = rms_to_brightness(0.05, minimum=0.15, gain=1.0)
    mid = rms_to_brightness(0.10, minimum=0.15, gain=1.0)
    high = rms_to_brightness(1.0, minimum=0.15, gain=1.0)
    assert 0.15 < low < mid < high <= 1.0, (low, mid, high)
    # Gain amplifies the response.
    assert rms_to_brightness(0.10, minimum=0.15, gain=2.0) > mid


def test_rank_loopback_candidates_orders_tiers():
    """Ranking must order Tier 1..4 and dedupe by device_id / dev identity."""
    from aymashtain.audio.engine import _rank_loopback_candidates

    t1_high = object()
    t1_low = object()
    t2_mm = object()
    t2_dup = object()
    t2_con = object()
    t2_com = object()
    t3_a = object()
    t3_b = object()
    t4_vm = object()
    empty_a = object()
    empty_b = object()

    entries = [
        (t4_vm, 0.0, "id-vm", "VoiceMeeter Input"),
        (t3_b, 0.0, "id-b", "Zeta Speakers"),
        (t2_com, 0.0, "id-com", "Communications"),
        (empty_b, 0.0, "", "Empty B"),
        (t2_con, 0.0, "id-con", "Console"),
        (empty_a, 0.0, "", "Empty A"),
        (t2_mm, 0.0, "id-mm", "Multimedia"),
        (t2_dup, 0.0, "id-mm", "Multimedia duplicate"),
        (t1_low, 0.25, "id-lo", "Speakers Low"),
        (empty_a, 0.0, "", "Empty A duplicate"),
        (t1_high, 0.9, "id-hi", "Speakers High"),
        (t3_a, 0.0, "id-a", "Alpha Speakers"),
    ]

    ranked = _rank_loopback_candidates(entries, ["id-mm", "id-con", "id-com"])

    assert ranked == [
        t1_high,
        t1_low,
        t2_mm,
        t2_con,
        t2_com,
        t3_a,
        empty_a,
        empty_b,
        t3_b,
        t4_vm,
    ]


def test_rank_loopback_candidates_ignores_driver_noise_floor():
    """Noise-floor peaks (Voicemeeter 2**-32, Realtek ~1.6e-9, and exactly
    1e-4) must NOT enter Tier 1; only peaks above the threshold do."""
    from aymashtain.audio.engine import _rank_loopback_candidates

    vm = object()
    realtek = object()
    edge = object()
    loud = object()
    mm = object()
    con = object()
    comm = object()

    entries = [
        (vm, 2.3283064365386963e-10, "id-vm", "Voicemeeter Input"),
        (realtek, 1.6251785472931601e-09, "id-rt", "Speakers (Realtek)"),
        (edge, 1e-4, "id-edge", "Edge Noise"),
        (loud, 0.002, "id-loud", "Speakers Loud"),
        (comm, 0.0, "id-comm", "Communications"),
        (con, 0.0, "id-con", "Console"),
        (mm, 0.0, "id-mm", "Multimedia"),
    ]

    ranked = _rank_loopback_candidates(entries, ["id-mm", "id-con", "id-comm"])

    # Only the 0.002 entry enters Tier 1, ahead of Tier 2 defaults.
    assert ranked[0] is loud
    # Defaults follow in exact Multimedia, Console, Communications order.
    assert ranked[1:4] == [mm, con, comm]
    # Noise-floor entries all rank behind every Tier 2 default.
    assert ranked.index(vm) > 3
    assert ranked.index(realtek) > 3
    assert ranked.index(edge) > 3


def test_start_system_loopback_copies_device_name(monkeypatch):
    """start_system_loopback must copy wstream.device_name in loopback and
    peak-meter fallback modes."""
    from aymashtain.audio import engine as engine_mod

    monkeypatch.setattr(engine_mod.sys, "platform", "win32")

    wstream = MagicMock()
    wstream.mode = "wasapi_loopback"
    wstream.device_name = "Speakers (Realtek)"
    wstream.sample_rate = 48000
    monkeypatch.setattr(
        engine_mod, "_WasapiLoopbackStream", MagicMock(return_value=wstream)
    )

    engine = AudioEngine()
    engine.start_system_loopback()

    assert engine.mode == "wasapi_loopback"
    assert engine.sample_rate == 48000
    assert engine.device_name == "Speakers (Realtek)"
    assert engine._stream is wstream
    wstream.start.assert_called_once()

    peak_stream = MagicMock()
    peak_stream.mode = "wasapi_peak_meter"
    peak_stream.device_name = "all_metered_outputs"
    peak_stream.sample_rate = 22050
    monkeypatch.setattr(
        engine_mod, "_WasapiLoopbackStream", MagicMock(return_value=peak_stream)
    )
    monkeypatch.setattr(AudioEngine, "available", staticmethod(lambda: False))

    engine2 = AudioEngine()
    engine2.start_system_loopback()

    assert engine2.mode == "wasapi_peak_meter"
    assert engine2.sample_rate == 22050
    assert engine2.device_name == "all_metered_outputs"
    assert engine2._stream is peak_stream
    peak_stream.start.assert_called_once()
