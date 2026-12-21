"""Audio capture and the music → colour mapping used by dancing-lights mode.

``sounddevice``/``numpy`` are imported lazily: the app must still start on a
machine with no working audio backend, it just disables this tab.
"""

from __future__ import annotations

import queue
import sys
import threading
import time
from dataclasses import dataclass

SAMPLE_RATE = 22050
BLOCK_SIZE = 1024
BANDS = {"bass": (20, 250), "mid": (250, 2000), "treble": (2000, 8000)}

# ---------------------------------------------------------------------------
# Windows COM vtable slots used by _WasapiLoopbackStream.
# Verified against the Windows SDK 10.0.26100.0 headers on this machine
# (Audioclient.h, Endpointvolume.h, Mmdeviceapi.h) and Microsoft Learn.
# IUnknown occupies slots 0-2 (QueryInterface / AddRef / Release), so every
# interface-specific method starts at slot 3.
#
# Two documented facts that shaped the audio pipeline — do not "fix" these:
# * IAudioMeterInformation has NO GetPeakCount method. Its slot 3 is
#   GetPeakValue (Endpointvolume.h Vtbl: GetPeakValue, GetMeteringChannelCount,
#   GetChannelsPeakValues, QueryHardwareSupport).
# * A software peak meter ALWAYS reports 0.0 while the endpoint is in
#   exclusive mode (Voicemeeter locks its hardware output that way — see
#   https://learn.microsoft.com/windows/win32/api/endpointvolume/
#   nn-endpointvolume-iaudiometerinformation). A zero peak therefore never
#   proves silence: loopback capture on a shared endpoint is the only
#   trustworthy source and is tried on EVERY enumerated device, whether or
#   not its meter probe succeeded.
# ---------------------------------------------------------------------------
# vtable slots for IMMDevice methods (slots 3-5)
_VT_DEV_ACTIVATE = 3                   # IMMDevice::Activate
_VT_DEV_OPEN_PROPERTY_STORE = 4        # IMMDevice::OpenPropertyStore
_VT_DEV_GET_ID = 5                     # IMMDevice::GetId
# vtable slots for IPropertyStore methods (slots 4-5, shared with above
# because IPropertyStore is a separate interface; slots documented per
# Microsoft SDK ordering where IUnknown slots 0-2 are shared).
_VT_PROPSTORE_GET_VALUE = 5            # IPropertyStore::GetValue
# vtable slot for GetDefaultAudioEndpoint on IMMDeviceEnumerator
_VT_GET_DEFAULT_AUDIO_ENDPOINT = 4     # IMMDeviceEnumerator::GetDefaultAudioEndpoint
# AUDCLNT constants (AudioSessionTypes.h / Audioclient.h)
_AUDCLNT_SHAREMODE_SHARED = 0
_AUDCLNT_STREAMFLAGS_LOOPBACK = 0x00020000
_AUDCLNT_BUFFERFLAGS_SILENT = 0x00000002
_VT_IUNKNOWN_RELEASE = 2
_VT_ENUM_AUDIO_ENDPOINTS = 3           # IMMDeviceEnumerator::EnumAudioEndpoints
_VT_COLL_GET_COUNT = 3                 # IMMDeviceCollection::GetCount
_VT_COLL_ITEM = 4                      # IMMDeviceCollection::Item
_VT_METER_GET_PEAK_VALUE = 3           # IAudioMeterInformation::GetPeakValue
_VT_CLIENT_INITIALIZE = 3              # IAudioClient::Initialize
_VT_CLIENT_GET_MIX_FORMAT = 8          # IAudioClient::GetMixFormat
_VT_CLIENT_START = 10                  # IAudioClient::Start
_VT_CLIENT_STOP = 11                   # IAudioClient::Stop
_VT_CLIENT_GET_SERVICE = 14            # IAudioClient::GetService
_VT_CAPTURE_GET_BUFFER = 3             # IAudioCaptureClient::GetBuffer
_VT_CAPTURE_RELEASE_BUFFER = 4         # IAudioCaptureClient::ReleaseBuffer
_VT_CAPTURE_GET_NEXT_PACKET_SIZE = 5   # IAudioCaptureClient::GetNextPacketSize


_MIN_PEAK_THRESHOLD = 1e-4


def _rank_loopback_candidates(entries, default_ids):
    """Rank loopback audio device candidates.

    entries: list of (dev, peak, device_id, friendly_name)
    default_ids: [multimedia_id, console_id, communications_id] (ignore empty)

    Returns deduplicated list of dev objects (dedupe by device_id or id(dev) if empty),
    ordered:
      Tier 1: peak > _MIN_PEAK_THRESHOLD  (descending)
      Tier 2: matching default_ids in exact order Multimedia, Console, Communications
      Tier 3: friendly_name lower without "voicemeeter"
      Tier 4: remaining Voicemeeter endpoints
    """
    # Normalise default_ids: remove Nones/empties
    dh = [d for d in default_ids if d]  # e.g. {"VB-Audio Voicemeeter", ...}
    # Determine tier for each entry
    def tier_key(entry):
        dev, peak, dev_id, fname = entry
        # Tier 1: peak > _MIN_PEAK_THRESHOLD
        if peak > _MIN_PEAK_THRESHOLD:
            return (1, -peak)  # desc peak
        # Tier 2: matching default_ids in exact order Multimedia, Console, Communications
        if dev_id and dev_id in dh:
            # return tier 2 with order index
            try:
                order = dh.index(dev_id)
            except ValueError:
                order = 3
            return (2, order, dev_id)
        # Tier 3: friendly_name lower without "voicemeeter"
        fname_lower = (fname or "").lower()
        if "voicemeeter" not in fname_lower:
            return (3, fname_lower)
        # Tier 4: remaining Voicemeeter endpoints
        return (4, fname_lower)
    # Sort by tier key
    sorted_entries = sorted(entries, key=tier_key)
    # Deduplicate by device_id (prefer first occurrence) or id(dev) if device_id empty
    seen_ids = set()
    result = []
    for entry in sorted_entries:
        dev, peak, dev_id, fname = entry
        key = dev_id if dev_id else id(dev)
        if key in seen_ids:
            continue
        seen_ids.add(key)
        result.append(dev)
    return result


@dataclass
class AudioFrame:
    bass: float = 0.0
    mid: float = 0.0
    treble: float = 0.0
    rms: float = 0.0
    beat: bool = False


def bands_to_rgb(frame: AudioFrame, gain: float = 1.0) -> tuple[int, int, int]:
    """Map the three bands onto R/G/B with a normalised, gamma-ish curve.

    Bass drives red, mids green, treble blue; the strongest band is scaled to
    full so quiet passages still produce saturated colour instead of mud.
    """
    values = [max(0.0, frame.bass), max(0.0, frame.mid), max(0.0, frame.treble)]
    peak = max(values)
    if peak <= 1e-9:
        return (0, 0, 0)
    scaled = [min(1.0, (value / peak) * gain) ** 0.75 for value in values]
    return tuple(int(round(channel * 255)) for channel in scaled)  # type: ignore[return-value]


def rms_to_brightness(rms: float, minimum: float = 0.0, gain: float = 1.0) -> float:
    """Loudness → 0..1 brightness. minimum controls the floor (0.0 = silence produces 0 brightness)."""
    level = min(1.0, max(0.0, rms * 8.0 * gain) ** 0.6)
    return minimum + (1.0 - minimum) * level



class _WasapiLoopbackStream:
    """Pure-Python ctypes Windows WASAPI loopback + Exclusive-mode peak-meter fallback (Qt-free)."""

    def __init__(self, push_fn, block: int = BLOCK_SIZE) -> None:
        self._push_fn = push_fn
        self._block = block
        self._stop_evt = threading.Event()
        self._ready_evt = threading.Event()
        self._thread: threading.Thread | None = None
        self.sample_rate: int = 48000
        self.mode: str = "wasapi_loopback"
        self.device_name: str = ""
        self._init_error: Exception | None = None

    def start(self) -> None:
        self._stop_evt.clear()
        self._ready_evt.clear()
        self._init_error = None
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        self._ready_evt.wait(timeout=3.0)
        if self._init_error is not None:
            raise self._init_error
        if not self._ready_evt.is_set():
            self.stop()
            raise RuntimeError("WASAPI loopback init timed out")

    def stop(self) -> None:
        self._stop_evt.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        self._thread = None

    def close(self) -> None:
        self.stop()

    def _run(self) -> None:
        import ctypes
        import uuid
        from ctypes import POINTER, Structure, byref, c_float, c_int, c_uint, c_uint32, c_uint64, c_ushort, c_void_p
        import numpy as np

        class GUID(Structure):
            _fields_ = [
                ("Data1", c_uint32),
                ("Data2", c_ushort),
                ("Data3", c_ushort),
                ("Data4", ctypes.c_ubyte * 8),
            ]

        class PROPERTYKEY(Structure):
            _fields_ = [("fmtid", GUID), ("pid", c_uint32)]

        class PROPVARIANT(Structure):
            _fields_ = [
                ("vt", c_ushort),
                ("wReserved1", c_ushort),
                ("wReserved2", c_ushort),
                ("wReserved3", c_ushort),
                ("p", c_void_p),
                ("p2", c_void_p),
            ]

        # Configure ole32 helpers
        ole32 = ctypes.windll.ole32
        ole32.CoInitialize(None)
        ole32.PropVariantClear.argtypes = [POINTER(PROPVARIANT)]
        ole32.PropVariantClear.restype = ctypes.c_long
        ole32.CoTaskMemFree.argtypes = [c_void_p]
        ole32.CoTaskMemFree.restype = None

        class WAVEFORMATEX(Structure):
            _fields_ = [
                ("wFormatTag", c_ushort),
                ("nChannels", c_ushort),
                ("nSamplesPerSec", c_uint32),
                ("nAvgBytesPerSec", c_uint32),
                ("nBlockAlign", c_ushort),
                ("wBitsPerSample", c_ushort),
                ("cbSize", c_ushort),
            ]

        def make_guid(s: str) -> GUID:
            u = uuid.UUID(s)
            return GUID(u.time_low, u.time_mid, u.time_hi_version, (ctypes.c_ubyte * 8)(*u.bytes[8:]))

        def vcall(obj_ptr, idx, restype, *argtypes):
            vtbl = ctypes.cast(obj_ptr, POINTER(POINTER(c_void_p))).contents
            return ctypes.WINFUNCTYPE(restype, c_void_p, *argtypes)(vtbl[idx])

        enum_ptr = c_void_p()
        coll_ptr = c_void_p()
        meters: list[tuple[c_void_p, c_void_p]] = []
        # Declared up here so the `finally` cleanup is safe even when COM
        # init fails before enumeration ever runs.
        all_devs: list[c_void_p] = []
        client_ptr = c_void_p()
        cap_ptr = c_void_p()
        mix_ptr = c_void_p()
        started = False
        try:
            clsid_enum = make_guid("{BCDE0395-E52F-467C-8E3D-C4579291692E}")
            iid_enum = make_guid("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
            iid_client = make_guid("{1CB9AD4C-DBFA-4C32-B178-C2F568A703B2}")
            iid_cap = make_guid("{C8ADBD64-E71E-48A0-A4DE-185C395CD317}")
            iid_meter = make_guid("{C02216F6-8C67-4B5B-9D00-D008E73E0064}")

            hr = ole32.CoCreateInstance(byref(clsid_enum), None, 23, byref(iid_enum), byref(enum_ptr))
            if hr != 0:
                raise OSError(f"CoCreateInstance failed: 0x{hr & 0xFFFFFFFF:08X}")

            # Enumerate all active render endpoints (eRender=0, DEVICE_STATE_ACTIVE=1)
            hr = vcall(enum_ptr, _VT_ENUM_AUDIO_ENDPOINTS, ctypes.c_long, c_int, c_uint32, POINTER(c_void_p))(
                enum_ptr, 0, 1, byref(coll_ptr)
            )
            if hr != 0:
                raise OSError(f"EnumAudioEndpoints failed: 0x{hr & 0xFFFFFFFF:08X}")

            count = c_uint32(0)
            vcall(coll_ptr, _VT_COLL_GET_COUNT, ctypes.c_long, POINTER(c_uint32))(coll_ptr, byref(count))

            # Every active render endpoint is a loopback candidate, whether or
            # not its peak-meter probe succeeds: per Microsoft docs the
            # software meter reads a permanent 0.0 on exclusive-mode endpoints
            # (Voicemeeter locks its hardware output that way), while
            # shared-mode loopback capture on another endpoint still delivers
            # real PCM. Meter probes only order the candidates and feed the
            # synthetic fallback below.
            all_devs = []
            meter_peaks: list[tuple[float, c_void_p]] = []
            for i in range(count.value):
                dp = c_void_p()
                if vcall(coll_ptr, _VT_COLL_ITEM, ctypes.c_long, c_uint32, POINTER(c_void_p))(
                    coll_ptr, i, byref(dp)
                ) != 0:
                    continue
                all_devs.append(dp)
                mp = c_void_p()
                pk = c_float(0.0)
                if vcall(dp, _VT_DEV_ACTIVATE, ctypes.c_long, POINTER(GUID), c_uint32, c_void_p, POINTER(c_void_p))(
                    dp, byref(iid_meter), 23, None, byref(mp)
                ) == 0:
                    vcall(mp, _VT_METER_GET_PEAK_VALUE, ctypes.c_long, POINTER(c_float))(mp, byref(pk))
                    meters.append((dp, mp))
                    meter_peaks.append((float(pk.value), dp))
                # NOTE: no Release() on a failed meter probe — the device
                # pointer is still needed for the loopback attempt below and
                # for cleanup in `finally`.

            # -------------------------------------------------------------------------
            # Gather device IDs and friendly names via IPropertyStore
            # -------------------------------------------------------------------------
            PKEY_Device_FriendlyName = PROPERTYKEY(
                fmtid=make_guid("A45C254E-DF1C-4EFD-8020-67D146A850E0"),
                pid=14,
            )

            # Build entries: (dev, peak, device_id, friendly_name)
            entries: list[tuple[c_void_p, float, str, str]] = []
            # Map dp.value -> friendly_name for later mapping
            name_by_ptr: dict[int, str] = {}

            # Prepare default_ids by querying GetDefaultAudioEndpoint for each role
            # Roles: 1=Multimedia, 0=Console, 2=Communications
            default_ids: list[str] = []
            for role in (1, 0, 2):  # Multimedia, Console, Communications
                ptr = c_void_p()
                try:
                    hr = vcall(enum_ptr, _VT_GET_DEFAULT_AUDIO_ENDPOINT, ctypes.c_long,
                               c_int, c_uint32, POINTER(c_void_p))(
                                   enum_ptr, 0, role, byref(ptr)
                               )
                    if hr == 0 and ptr.value:
                        id_ptr = c_void_p()
                        try:
                            hr2 = vcall(ptr, _VT_DEV_GET_ID, ctypes.c_long,
                                        POINTER(c_void_p))(ptr, byref(id_ptr))
                            if hr2 == 0 and id_ptr.value:
                                default_ids.append(ctypes.wstring_at(id_ptr.value))
                        finally:
                            if id_ptr.value:
                                ole32.CoTaskMemFree(id_ptr)
                except Exception:
                    pass
                finally:
                    if ptr.value:
                        try:
                            vcall(ptr, _VT_IUNKNOWN_RELEASE, c_uint)(ptr)
                        except Exception:
                            pass

            # For each enumerated device, get device ID and friendly name
            for dp in all_devs:
                # Get device ID via IMMDevice::GetId (slot 5)
                dev_id_ptr = c_void_p()
                dev_id = ""
                try:
                    hr = vcall(dp, _VT_DEV_GET_ID, ctypes.c_long, POINTER(c_void_p))(dp, byref(dev_id_ptr))
                    if hr == 0 and dev_id_ptr.value:
                        dev_id = ctypes.wstring_at(dev_id_ptr.value)
                except Exception:
                    dev_id = ""
                finally:
                    if dev_id_ptr.value:
                        ole32.CoTaskMemFree(dev_id_ptr)

                # Get friendly name via OpenPropertyStore -> GetValue(PKEY_Device_FriendlyName)
                friendly_name = ""
                prop_store = c_void_p()
                try:
                    hr = vcall(dp, _VT_DEV_OPEN_PROPERTY_STORE, ctypes.c_long, c_uint32,
                               POINTER(c_void_p))(dp, 0, byref(prop_store))
                    if hr == 0 and prop_store.value:
                        var = PROPVARIANT()
                        try:
                            hr2 = vcall(prop_store, _VT_PROPSTORE_GET_VALUE, ctypes.c_long,
                                        POINTER(PROPERTYKEY), POINTER(PROPVARIANT))(
                                prop_store, byref(PKEY_Device_FriendlyName), byref(var)
                            )
                            if hr2 == 0 and var.vt == 31 and var.p:
                                friendly_name = ctypes.wstring_at(var.p)
                        finally:
                            ole32.PropVariantClear(byref(var))
                except Exception:
                    friendly_name = ""
                finally:
                    if prop_store.value:
                        try:
                            vcall(prop_store, _VT_IUNKNOWN_RELEASE, c_uint)(prop_store)
                        except Exception:
                            pass

                # Determine peak from meter_peaks
                peak = 0.0
                for pv, dpm in meter_peaks:
                    try:
                        if dpm.value == dp.value:
                            peak = pv
                            break
                    except Exception:
                        pass

                entries.append((dp, peak, dev_id, friendly_name))
                name_by_ptr[dp.value] = friendly_name

            # Rank candidates via _rank_loopback_candidates
            ranked_devs = _rank_loopback_candidates(entries, default_ids)

            # Use ranked devs as candidate order; build name_by_ptr mapping
            candidate_devs = ranked_devs

            use_loopback = False
            for dev in candidate_devs:
                try:
                    # release previous attempt resources
                    if cap_ptr.value:
                        try:
                            vcall(cap_ptr, _VT_IUNKNOWN_RELEASE, c_uint)(cap_ptr)
                        except Exception:
                            pass
                        cap_ptr = c_void_p()
                    if client_ptr.value:
                        try:
                            vcall(client_ptr, _VT_IUNKNOWN_RELEASE, c_uint)(client_ptr)
                        except Exception:
                            pass
                        client_ptr = c_void_p()
                    if mix_ptr.value:
                        ole32.CoTaskMemFree(mix_ptr)
                        mix_ptr = c_void_p()

                    # IMMDevice::Activate -> IAudioClient (documented activation path)
                    hr = vcall(dev, _VT_DEV_ACTIVATE, ctypes.c_long, POINTER(GUID), c_uint32, c_void_p, POINTER(c_void_p))(
                        dev, byref(iid_client), 23, None, byref(client_ptr)
                    )
                    if hr != 0:
                        continue
                    # GetMixFormat is documented as callable before Initialize
                    hr = vcall(client_ptr, _VT_CLIENT_GET_MIX_FORMAT, ctypes.c_long, POINTER(c_void_p))(client_ptr, byref(mix_ptr))
                    if hr != 0:
                        continue
                    fmt = ctypes.cast(mix_ptr, POINTER(WAVEFORMATEX)).contents
                    ch = max(1, int(fmt.nChannels))
                    sr = max(8000, int(fmt.nSamplesPerSec))
                    bps = int(fmt.wBitsPerSample)
                    # Shared + LOOPBACK. Fails with AUDCLNT_E_DEVICE_IN_USE on
                    # endpoints locked in exclusive mode (Voicemeeter) — those
                    # devices are simply skipped and the next candidate tried.
                    hr = vcall(
                        client_ptr, _VT_CLIENT_INITIALIZE, ctypes.c_long,
                        c_int, c_uint32, ctypes.c_int64, ctypes.c_int64, c_void_p, c_void_p
                    )(client_ptr, _AUDCLNT_SHAREMODE_SHARED, _AUDCLNT_STREAMFLAGS_LOOPBACK, 10_000_000, 0, mix_ptr, None)
                    if hr != 0:
                        continue
                    hr = vcall(client_ptr, _VT_CLIENT_GET_SERVICE, ctypes.c_long, POINTER(GUID), POINTER(c_void_p))(
                        client_ptr, byref(iid_cap), byref(cap_ptr)
                    )
                    if hr != 0:
                        continue
                    hr = vcall(client_ptr, _VT_CLIENT_START, ctypes.c_long)(client_ptr)
                    if hr != 0:
                        continue
                    started = True
                    use_loopback = True
                    self.sample_rate = sr
                    self.mode = "wasapi_loopback"
                    # Set device name from the friendly name mapping
                    self.device_name = name_by_ptr.get(dev.value, "")
                    break
                except Exception:
                    use_loopback = False
                    started = False
                    continue

            if use_loopback:
                self._ready_evt.set()
                # Slot map (IAudioCaptureClient Vtbl): GetBuffer=3,
                # ReleaseBuffer=4, GetNextPacketSize=5. GetBuffer's documented
                # parameter order is (ppData, pNumFramesToRead, pdwFlags,
                # pu64DevicePosition, pu64QPCPosition) — data pointer FIRST.
                get_next = vcall(cap_ptr, _VT_CAPTURE_GET_NEXT_PACKET_SIZE, ctypes.c_long, POINTER(c_uint32))
                get_buf = vcall(
                    cap_ptr, _VT_CAPTURE_GET_BUFFER, ctypes.c_long,
                    POINTER(c_void_p), POINTER(c_uint32), POINTER(c_uint32), POINTER(c_uint64), POINTER(c_uint64)
                )
                rel_buf = vcall(cap_ptr, _VT_CAPTURE_RELEASE_BUFFER, ctypes.c_long, c_uint32)
                pkt, data_ptr, num_frames, flags, pos, qpc = (
                    c_uint32(0), c_void_p(), c_uint32(0), c_uint32(0), c_uint64(0), c_uint64(0)
                )
                while not self._stop_evt.is_set():
                    hr = get_next(cap_ptr, byref(pkt))
                    if hr != 0 or pkt.value == 0:
                        time.sleep(0.01)
                        continue
                    while pkt.value > 0 and not self._stop_evt.is_set():
                        if get_buf(cap_ptr, byref(data_ptr), byref(num_frames), byref(flags), byref(pos), byref(qpc)) != 0:
                            break
                        nf = int(num_frames.value)
                        if nf > 0:
                            if flags.value & _AUDCLNT_BUFFERFLAGS_SILENT:
                                # SILENT packet: buffer contents undefined, push zeros.
                                mono = np.zeros((nf, 1), dtype=np.float32)
                            elif bps == 32:
                                raw = ctypes.string_at(data_ptr.value, nf * ch * 4)
                                mono = np.frombuffer(raw, dtype=np.float32).reshape(-1, ch).mean(axis=1, dtype=np.float32).reshape(-1, 1)
                            elif bps == 16:
                                raw = ctypes.string_at(data_ptr.value, nf * ch * 2)
                                mono = (np.frombuffer(raw, dtype=np.int16).astype(np.float32).reshape(-1, ch) / 32768.0).mean(axis=1, dtype=np.float32).reshape(-1, 1)
                            else:
                                mono = np.zeros((nf, 1), dtype=np.float32)
                            self._push_fn(mono)
                        rel_buf(cap_ptr, nf)
                        if get_next(cap_ptr, byref(pkt)) != 0:
                            break
            else:
                # Fallback: Windows IAudioMeterInformation 50 Hz envelope across
                # all metered outputs. Only trustworthy on shared endpoints
                # (software meters read 0.0 in exclusive mode — see the slot
                # comment at the top of this module).
                if not meters:
                    raise RuntimeError("No active Windows audio render endpoints found")
                self.sample_rate = SAMPLE_RATE
                self.mode = "wasapi_peak_meter"
                self.device_name = "all_metered_outputs"
                self._ready_evt.set()
                t = np.arange(self._block, dtype=np.float32) / float(self.sample_rate)
                w_bass = np.sin(2.0 * np.pi * 100.0 * t).astype(np.float32)
                w_mid = np.sin(2.0 * np.pi * 800.0 * t).astype(np.float32)
                w_high = np.sin(2.0 * np.pi * 3500.0 * t).astype(np.float32)
                prev_pk = 0.0
                pk_val = c_float(0.0)
                while not self._stop_evt.is_set():
                    # Last-resort source: endpoint peak meters. On shared
                    # endpoints these report real peaks (0.0..1.0); on
                    # exclusive-mode endpoints the software meter is pinned at
                    # 0.0 by design (Microsoft docs), which is why loopback /
                    # Stereo Mix are always preferred above.
                    max_pk = 0.0
                    for _dp, mp in meters:
                        try:
                            if vcall(mp, _VT_METER_GET_PEAK_VALUE, ctypes.c_long, POINTER(c_float))(mp, byref(pk_val)) == 0:
                                if pk_val.value > max_pk:
                                    max_pk = float(pk_val.value)
                        except Exception:
                            pass
                    delta = max(0.0, max_pk - prev_pk)
                    prev_pk = prev_pk * 0.7 + max_pk * 0.3
                    # Modulate bass/mid/treble carriers from live peak + beat transient
                    sig = (
                        (max_pk * 0.85 + delta * 1.4) * w_bass
                        + (max_pk * 0.55) * w_mid
                        + (max_pk * 0.35 + delta * 1.1) * w_high
                    ).astype(np.float32)
                    self._push_fn(sig.reshape(-1, 1))
                    time.sleep(0.02)
        except Exception as exc:
            self._init_error = exc
            self._ready_evt.set()
        finally:
            if started and client_ptr.value:
                try:
                    vcall(client_ptr, _VT_CLIENT_STOP, ctypes.c_long)(client_ptr)
                except Exception:
                    pass
            if mix_ptr.value:
                ole32.CoTaskMemFree(mix_ptr)
            for p in (cap_ptr, client_ptr, coll_ptr, enum_ptr):
                if p.value:
                    try:
                        vcall(p, _VT_IUNKNOWN_RELEASE, c_uint)(p)
                    except Exception:
                        pass
            for _dp, mp in meters:
                if mp.value:
                    try:
                        vcall(mp, _VT_IUNKNOWN_RELEASE, c_uint)(mp)
                    except Exception:
                        pass
            for dp in all_devs:
                if dp.value:
                    try:
                        vcall(dp, _VT_IUNKNOWN_RELEASE, c_uint)(dp)
                    except Exception:
                        pass
            ole32.CoUninitialize()

class AudioEngine:
    """Captures from a microphone, Windows loopback, or an audio file."""

    def __init__(self, sample_rate: int = SAMPLE_RATE, block: int = BLOCK_SIZE) -> None:
        self.sample_rate = sample_rate
        self.block = block
        self.device_name: str = ""
        self._queue: queue.Queue = queue.Queue(maxsize=8)
        self._stream = None
        self._stop = threading.Event()
        self._file_data = None
        self._file_pos = 0
        self._last_bass = 0.0
        self._beat_cooldown = 0.0
        self.frame = AudioFrame()
        self.error: str | None = None
        self.mode: str = "idle"

    # --- backend ----------------------------------------------------------

    @staticmethod
    def available() -> bool:
        try:
            import numpy  # noqa: F401
            import sounddevice  # noqa: F401
        except Exception:
            return False
        return True

    @staticmethod
    def _sd():
        import sounddevice as sd

        return sd

    def list_inputs(self) -> list[tuple[int, str, str]]:
        if not self.available():
            return []
        sd = self._sd()
        hostapis = sd.query_hostapis()
        return [
            (index, device["name"], hostapis[device["hostapi"]]["name"])
            for index, device in enumerate(sd.query_devices())
            if device["max_input_channels"] > 0
        ]

    def list_outputs(self) -> list[tuple[int, str, str]]:
        if not self.available():
            return []
        sd = self._sd()
        hostapis = sd.query_hostapis()
        return [
            (index, device["name"], hostapis[device["hostapi"]]["name"])
            for index, device in enumerate(sd.query_devices())
            if device["max_output_channels"] > 0
        ]

    # --- sources ----------------------------------------------------------

    def _candidate_samplerates(self, sd, device_index: int | None) -> list[int]:
        rates: list[int] = []
        try:
            info = sd.query_devices(device_index, kind="input") if device_index is not None else sd.query_devices(kind="input")
            default_sr = int(round(float(info.get("default_samplerate", 0) or 0)))
            if default_sr >= 8000:
                rates.append(default_sr)
        except Exception:
            pass
        for fallback in (48000, 44100, self.sample_rate, 22050):
            if fallback not in rates:
                rates.append(fallback)
        return rates

    def _open_input_stream(self, sd, device_index: int | None, channels: int, callback) -> None:
        last_exc: Exception | None = None
        for rate in self._candidate_samplerates(sd, device_index):
            try:
                stream = sd.InputStream(
                    device=device_index,
                    channels=max(1, channels),
                    samplerate=rate,
                    blocksize=self.block,
                    callback=callback,
                )
                stream.start()
                self.sample_rate = rate
                self._stream = stream
                return
            except Exception as exc:
                last_exc = exc
        raise RuntimeError(f"Could not open audio input (device={device_index}): {last_exc}")

    def find_loopback_input(self) -> int | None:
        """Return the best Stereo Mix / Voicemeeter / loopback input index, or None."""
        if not self.available():
            return None
        sd = self._sd()
        hostapis = sd.query_hostapis()
        api_rank = {"Windows WASAPI": 0, "Windows DirectSound": 1, "MME": 2}
        hints = ("stereo mix", "voicemeeter out b1", "voicemeeter out a1", "voicemeeter out", "loopback", "what u hear", "monitor")
        candidates: list[tuple[int, int, int]] = []
        for idx, dev in enumerate(sd.query_devices()):
            if dev.get("max_input_channels", 0) <= 0:
                continue
            name = str(dev.get("name", "")).lower()
            api_name = hostapis[dev["hostapi"]]["name"]
            if api_name == "Windows WDM-KS":
                continue
            for h_rank, hint in enumerate(hints):
                if hint in name:
                    candidates.append((h_rank, api_rank.get(api_name, 5), idx))
                    break
        if not candidates:
            return None
        candidates.sort()
        return candidates[0][2]

    def start_microphone(self, device_index: int | None = None) -> None:
        sd = self._require()
        self.stop()

        def callback(indata, _frames, _time, _status):
            self._push(indata.copy())

        self._open_input_stream(sd, device_index, channels=1, callback=callback)
        self.mode = "mic"

    def start_system_loopback(self, output_index: int | None = None) -> None:
        """Capture playing system audio via WASAPI loopback, Stereo Mix, or Voicemeeter Out."""
        self.stop()
        native_peak_meter: _WasapiLoopbackStream | None = None
        if sys.platform == "win32":
            try:
                wstream = _WasapiLoopbackStream(self._push, block=self.block)
                wstream.start()
                if wstream.mode == "wasapi_loopback":
                    self.sample_rate = wstream.sample_rate
                    self._stream = wstream
                    self.mode = wstream.mode
                    self.device_name = wstream.device_name
                    return
                # Peak-meter mode is a last-resort synthetic fallback. Prefer a real
                # Stereo Mix / Voicemeeter Out capture device when available, because
                # Voicemeeter exclusive-mode endpoints can report 0 peak while audio is
                # actually routed through Voicemeeter.
                native_peak_meter = wstream
            except Exception as exc:
                self.error = f"Native WASAPI loopback unavailable: {exc}"

        sd = None
        if self.available():
            try:
                sd = self._sd()
            except Exception:
                sd = None

        def callback(indata, _frames, _time, _status):
            self._push(indata.copy())

        if sd is not None and sys.platform == "win32" and hasattr(sd, "WasapiSettings"):
            try:
                wasapi_extra = sd.WasapiSettings(loopback=True)
            except TypeError:
                wasapi_extra = None
            if wasapi_extra is not None:
                try:
                    device = output_index if output_index is not None else sd.default.device[1]
                    info = sd.query_devices(device)
                    sr = int(round(float(info.get("default_samplerate", 48000) or 48000)))
                    stream = sd.InputStream(
                        device=device,
                        channels=min(2, max(1, int(info.get("max_output_channels", 2)))),
                        samplerate=sr,
                        blocksize=self.block,
                        extra_settings=wasapi_extra,
                        callback=callback,
                    )
                    stream.start()
                    self.sample_rate = sr
                    self._stream = stream
                    self.mode = "wasapi_loopback"
                    self.device_name = str(info.get("name", "") or "")
                    if native_peak_meter is not None:
                        native_peak_meter.stop()
                        native_peak_meter.close()
                    return
                except Exception as exc:
                    self.error = f"WASAPI loopback unavailable: {exc}"

        loop_idx = self.find_loopback_input() if sd is not None else None
        if loop_idx is not None and sd is not None:
            try:
                info = sd.query_devices(loop_idx)
                self.device_name = str(info.get("name", "") or "")
                ch = min(2, max(1, int(info.get("max_input_channels", 1))))
                self._open_input_stream(sd, loop_idx, channels=ch, callback=callback)
                self.mode = "stereo_mix"
                if native_peak_meter is not None:
                    native_peak_meter.stop()
                    native_peak_meter.close()
                return
            except Exception as exc:
                self.error = f"Loopback input unavailable: {exc}"

        if native_peak_meter is not None:
            self.sample_rate = native_peak_meter.sample_rate
            self._stream = native_peak_meter
            self.mode = native_peak_meter.mode
            self.device_name = native_peak_meter.device_name
            return

        raise RuntimeError(
            "No loopback device found (Stereo Mix / Voicemeeter Out). "
            "Enable Stereo Mix in Windows Sound Settings or choose a Microphone input."
        )

    def start_file(self, path: str) -> None:
        sd = self._require()
        import soundfile as sf

        self.stop()
        data, sample_rate = sf.read(path, dtype="float32", always_2d=True)
        if data.shape[1] > 1:
            data = data.mean(axis=1, keepdims=True)
        self._file_data = data
        self._file_pos = 0
        self._stop.clear()

        def callback(outdata, frames, _time, _status):
            if self._stop.is_set() or self._file_data is None:
                outdata[:] = 0
                raise sd.CallbackStop
            remaining = len(self._file_data) - self._file_pos
            if remaining <= 0:
                outdata[:] = 0
                raise sd.CallbackStop
            take = min(frames, remaining)
            outdata[:take] = self._file_data[self._file_pos : self._file_pos + take]
            outdata[take:] = 0
            self._file_pos += take
            self._push(outdata[:take].copy())

        self._stream = sd.OutputStream(
            samplerate=sample_rate, channels=1, blocksize=self.block, callback=callback
        )
        self._stream.start()
        self.mode = "file"

    def stop(self) -> None:
        self._stop.set()
        stream, self._stream = self._stream, None
        if stream is not None:
            try:
                stream.stop()
                stream.close()
            except Exception:
                pass
        self._file_data = None
        self._file_pos = 0

    @property
    def running(self) -> bool:
        return self._stream is not None

    # --- analysis ---------------------------------------------------------

    def analyse(self) -> AudioFrame:
        """Consume the newest block and update band energies. Cheap enough for 30 Hz."""
        import numpy as np

        latest = None
        while True:
            try:
                latest = self._queue.get_nowait()
            except queue.Empty:
                break
        if latest is None:
            return self.frame

        samples = latest[:, 0].astype(np.float32)
        if samples.size < 64:
            return self.frame

        windowed = samples * np.hanning(samples.size)
        spectrum = np.abs(np.fft.rfft(windowed))
        freqs = np.fft.rfftfreq(samples.size, 1.0 / self.sample_rate)

        def band_energy(low: float, high: float) -> float:
            mask = (freqs >= low) & (freqs < high)
            return float(np.mean(spectrum[mask])) if mask.any() else 0.0

        bass = band_energy(*BANDS["bass"])
        mid = band_energy(*BANDS["mid"])
        treble = band_energy(*BANDS["treble"])
        rms = float(np.sqrt(np.mean(samples**2)))

        now = time.time()
        beat = bass > self._last_bass * 1.6 and bass > 0.02 and now > self._beat_cooldown
        if beat:
            self._beat_cooldown = now + 0.15
        self._last_bass = 0.85 * self._last_bass + 0.15 * bass

        self.frame = AudioFrame(bass=bass, mid=mid, treble=treble, rms=rms, beat=beat)
        return self.frame

    def poll(self) -> AudioFrame:
        """Alias for analyse() (task-facing name)."""
        return self.analyse()

    # --- internals --------------------------------------------------------

    def _require(self):
        if not self.available():
            raise RuntimeError("sounddevice/numpy are not installed")
        self.error = None
        return self._sd()

    def _push(self, block) -> None:
        try:
            self._queue.put_nowait(block)
        except queue.Full:
            pass
