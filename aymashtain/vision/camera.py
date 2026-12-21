"""Webcam verification: measure what the strip actually emitted.

``analyse_region`` is pure numpy so it can be unit tested without a camera.
"""

from __future__ import annotations

import colorsys
import contextlib
import io
import os
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

#: A frame must be brighter than this mean (0..255) to count as a real camera.
FRAME_MIN_MEAN = 8.0
#: A frame must have at least this much pixel variation to count as real.
#: Black/virtual feeds (obsensor adapters, stale DSHOW devices) sit near 0.
FRAME_MIN_STD = 3.0


@dataclass(frozen=True)
class CameraProbe:
    """Result of probing one camera index across the available backends."""

    index: int
    opened: bool = False
    valid: bool = False
    mean: float = 0.0
    std: float = 0.0
    backend: str = ""
    score: float = 0.0
    read_ms: float = 0.0
    motion: float = 0.0          # average per‑pixel absolute change between two frames
    is_live: bool = False        # True if motion > motion_threshold (≈0.05)


def frame_stats(frame) -> tuple[float, float]:
    """Return ``(mean, std)`` for a frame, safely handling empty input."""
    import numpy as np

    if frame is None:
        return 0.0, 0.0
    try:
        array = np.asarray(frame, dtype="float32")
    except Exception:
        return 0.0, 0.0
    if array.size == 0:
        return 0.0, 0.0
    return float(array.mean()), float(array.std())


def max_channel_std(frame) -> float:
    """Return the largest per-channel spatial std, or 0.0 for empty input."""
    import numpy as np

    if frame is None:
        return 0.0
    try:
        array = np.asarray(frame, dtype="float32")
    except Exception:
        return 0.0
    if array.size == 0:
        return 0.0
    if array.ndim >= 3:
        channels = array.shape[2]
        if channels <= 0:
            return 0.0
        return float(max(array[:, :, c].std() for c in range(channels)))
    return float(array.std())


def is_valid_camera_frame(frame) -> bool:
    """True when a frame looks like a real webcam image, not black/virtual.

    A flat solid-color frame (e.g. solid green [0, 136, 0]) has a high
    flattened cross-channel std but zero spatial variation inside every
    channel, so per-channel texture is also required.
    """
    mean, std = frame_stats(frame)
    return (
        mean > FRAME_MIN_MEAN
        and std > FRAME_MIN_STD
        and max_channel_std(frame) > FRAME_MIN_STD
    )


@contextlib.contextmanager
def suppress_opencv_noise():
    """Best-effort silencing of OpenCV's native backend probing chatter.

    OpenCV's C++ layer writes ``VIDEOIO(...)`` / backend probe errors
    (e.g. ``obsensor_uvc_stream_channel Camera index out of range``)
    straight to the process stderr, bypassing Python logging. We lower
    its log level where the build exposes an API, then temporarily
    redirect the Python-level stdout/stderr and the real stderr file
    descriptor to ``os.devnull`` for the duration of the block.
    Everything is restored on exit, even if the body raises.
    """
    os.environ.setdefault("OPENCV_LOG_LEVEL", "SILENT")
    os.environ.setdefault("OPENCV_VIDEOIO_DEBUG", "0")
    try:
        import cv2

        try:
            cv2.utils.logging.setLogLevel(cv2.utils.logging.LOG_LEVEL_SILENT)
        except Exception:
            pass
        try:
            if hasattr(cv2, "setLogLevel"):
                cv2.setLogLevel(0)
        except Exception:
            pass
    except Exception:
        pass

    sink = io.StringIO()
    saved_stderr_fd: int | None = None
    devnull_fd: int | None = None
    try:
        stderr_fd = sys.stderr.fileno()
        saved_stderr_fd = os.dup(stderr_fd)
        devnull_fd = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull_fd, stderr_fd)
    except Exception:
        # Partial setup (e.g. under an output capturer without a real fd):
        # close whatever we managed to open so no descriptor leaks.
        for fd in (devnull_fd, saved_stderr_fd):
            if fd is not None:
                try:
                    os.close(fd)
                except Exception:
                    pass
        saved_stderr_fd = None
        devnull_fd = None

    try:
        with contextlib.redirect_stderr(sink), contextlib.redirect_stdout(sink):
            yield
    finally:
        if saved_stderr_fd is not None and devnull_fd is not None:
            try:
                os.dup2(saved_stderr_fd, sys.stderr.fileno())
            except Exception:
                pass
        for fd in (saved_stderr_fd, devnull_fd):
            if fd is not None:
                try:
                    os.close(fd)
                except Exception:
                    pass


@dataclass
class Sample:
    rgb: tuple[int, int, int]
    hue: float
    saturation: float
    brightness: float
    white_contamination: float
    expected_rgb: tuple[int, int, int] | None = None
    hue_error: float | None = None
    label: str = ""
    meta: dict = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        if self.hue_error is None:
            return True
        return self.hue_error <= 20.0 and self.white_contamination <= 0.45


def _to_float_array(frame):
    import numpy as np

    array = np.asarray(frame, dtype="float32")
    if array.ndim != 3 or array.shape[2] < 3:
        raise ValueError("frame must be HxWx3 RGB")
    return array[:, :, :3]


def crop_region(frame, region: Sequence[float]):
    """``region`` is (x0, y0, x1, y1) in 0..1 coordinates."""
    height, width = frame.shape[0], frame.shape[1]
    x0, y0, x1, y1 = region
    left, right = sorted((int(x0 * width), int(x1 * width)))
    top, bottom = sorted((int(y0 * height), int(y1 * height)))
    right = max(right, left + 1)
    bottom = max(bottom, top + 1)
    return frame[top:bottom, left:right]


def auto_detect_strip_region(
    baseline_frame,
    active_frame,
    min_area_fraction: float = 0.0005,
    margin: float = 0.05,
) -> tuple[float, float, float, float] | None:
    """Detect the bounding box (x0, y0, x1, y1) of the illuminated LED strip in camera view."""
    if baseline_frame is None or active_frame is None:
        return None
    try:
        import cv2
        import numpy as np

        h, w = baseline_frame.shape[:2]
        gray_base = cv2.cvtColor(baseline_frame, cv2.COLOR_RGB2GRAY).astype("float32")
        gray_act = cv2.cvtColor(active_frame, cv2.COLOR_RGB2GRAY).astype("float32")

        # Intensity delta
        diff = np.abs(gray_act - gray_base)
        diff_u8 = np.clip(diff, 0, 255).astype(np.uint8)
        diff_blur = cv2.GaussianBlur(diff_u8, (9, 9), 0)

        # Threshold for significantly changed pixels
        _, thresh = cv2.threshold(diff_blur, 18, 255, cv2.THRESH_BINARY)

        # Morphological dilation proportional to resolution to connect adjacent diodes
        kw = max(3, int(w * 0.015) | 1)
        kh = max(3, int(h * 0.015) | 1)
        kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (kw, kh))
        dilated = cv2.dilate(thresh, kernel, iterations=1)

        contours, _ = cv2.findContours(dilated, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        if not contours:
            return None

        total_frame_area = float(w * h)
        valid_boxes = []
        for c in contours:
            area = cv2.contourArea(c)
            if area >= total_frame_area * min_area_fraction:
                x, y, bw, bh = cv2.boundingRect(c)
                valid_boxes.append((x, y, x + bw, y + bh))

        if not valid_boxes:
            largest = max(contours, key=cv2.contourArea)
            x, y, bw, bh = cv2.boundingRect(largest)
            valid_boxes.append((x, y, x + bw, y + bh))

        # Union all valid illuminated areas
        min_x = min(b[0] for b in valid_boxes)
        min_y = min(b[1] for b in valid_boxes)
        max_x = max(b[2] for b in valid_boxes)
        max_y = max(b[3] for b in valid_boxes)

        # Expand margin slightly to include ambient diode glow
        pad_x = int(w * margin)
        pad_y = int(h * margin)
        x0 = max(0, min_x - pad_x) / float(w)
        y0 = max(0, min_y - pad_y) / float(h)
        x1 = min(w, max_x + pad_x) / float(w)
        y1 = min(h, max_y + pad_y) / float(h)

        return (round(x0, 3), round(y0, 3), round(x1, 3), round(y1, 3))
    except Exception:
        return None


def crop_and_save_roi(
    source_image_path: Path,
    region: Sequence[float],
    target_path: Path | None = None,
) -> Path:
    """Crop an image file to the specified region and save it for AI vision inspection."""
    import cv2

    if target_path is None:
        target_path = source_image_path.with_name(f"{source_image_path.stem}_roi.jpg")

    try:
        bgr = cv2.imread(str(source_image_path))
        if bgr is None:
            return source_image_path
        h, w = bgr.shape[:2]
        x0, y0, x1, y1 = region
        left, right = sorted((int(x0 * w), int(x1 * w)))
        top, bottom = sorted((int(y0 * h), int(y1 * h)))
        left = max(0, left)
        top = max(0, top)
        right = min(w, max(right, left + 10))
        bottom = min(h, max(bottom, top + 10))
        cropped = bgr[top:bottom, left:right]
        cv2.imwrite(str(target_path), cropped)
        return target_path
    except Exception:
        return source_image_path



def analyse_region(
    frame,
    region: Sequence[float] = (0.3, 0.35, 0.7, 0.65),
    expected_rgb: tuple[int, int, int] | None = None,
    label: str = "",
    sample_mode: str = "glow",
) -> Sample:
    """Average the sample window and report colour quality.

    ``white_contamination`` is ``min(r,g,b) / max(r,g,b)``: 0 means a fully
    saturated colour, 1 means the strip is washing the colour out with white,
    which is the exact symptom of merging brightness into the colour frame.

    If ``sample_mode == 'glow'``, direct LED sensor clipping (glare where all channels > 240)
    is suppressed in favor of the ambient LED halo so diode overexposure does not
    skew color fidelity.
    """

    patch = crop_region(_to_float_array(frame), region)
    pixels = patch.reshape(-1, 3)
    if sample_mode == "glow":
        # Glare is where R, G, and B are all washed out near maximum
        clipped = (pixels[:, 0] >= 242) & (pixels[:, 1] >= 242) & (pixels[:, 2] >= 242)
        valid = pixels[~clipped]
        if valid.shape[0] > 10:
            pixels = valid

    if pixels.size == 0:
        return Sample(rgb=(0, 0, 0), hue=0.0, saturation=0.0, brightness=0.0, white_contamination=0.0, expected_rgb=expected_rgb, hue_error=None, label=label, meta={'pixels': 0, 'sample_mode': sample_mode})
    mean = pixels.mean(axis=0)
    r, g, b = (float(channel) for channel in mean)
    peak = max(r, g, b)
    floor = min(r, g, b)

    hue, saturation, value = colorsys.rgb_to_hsv(r / 255.0, g / 255.0, b / 255.0)
    contamination = float(floor / peak) if peak > 1e-6 else 0.0

    hue_error = None
    if expected_rgb is not None:
        expected_hue = colorsys.rgb_to_hsv(*(channel / 255.0 for channel in expected_rgb))[0] * 360
        delta = abs((hue * 360) - expected_hue) % 360
        hue_error = float(min(delta, 360 - delta))

    return Sample(
        rgb=(int(round(r)), int(round(g)), int(round(b))),
        hue=float(hue * 360.0),
        saturation=float(saturation),
        brightness=float(value),
        white_contamination=contamination,
        expected_rgb=expected_rgb,
        hue_error=hue_error,
        label=label,
        meta={"pixels": int(patch.shape[0] * patch.shape[1]), "sample_mode": sample_mode},
    )


def compare_samples(
    before: Sample, after: Sample, threshold: float = 14.0
) -> dict:
    """Compare baseline (before) and reaction (after) samples to determine if LED reacted.

    Returns a dictionary of metrics for the trial:
    - delta_rgb: Euclidean color distance (0-441)
    - delta_hue: Degree difference in hue (0-180)
    - delta_bri: Absolute difference in brightness (0-1)
    - is_reaction: bool (True if delta exceeds noise threshold)
    - reaction_type: 'blank', 'power_off', 'power_on', 'color_change', 'brightness_change', 'effect'
    - confidence: float (0.0 to 1.0)
    - summary: human-readable note
    """
    import math

    dr = after.rgb[0] - before.rgb[0]
    dg = after.rgb[1] - before.rgb[1]
    db = after.rgb[2] - before.rgb[2]
    delta_rgb = math.sqrt(dr * dr + dg * dg + db * db)
    delta_bri = abs(after.brightness - before.brightness)

    dh = abs(after.hue - before.hue) % 360
    delta_hue = min(dh, 360 - dh)

    # Significant reaction if color changed or large brightness shift occurred
    is_reaction = (delta_rgb >= threshold) or (delta_bri >= 0.12 and delta_rgb >= 8.0)

    if not is_reaction:
        reaction_type = "blank"
        summary = "No change (Blank)"
        confidence = max(0.0, 1.0 - (delta_rgb / threshold))
    elif after.brightness < 0.05 and before.brightness > 0.12:
        reaction_type = "power_off"
        summary = f"Strip turned OFF (bri {before.brightness:.2f} -> {after.brightness:.2f})"
        confidence = 0.95
    elif before.brightness < 0.05 and after.brightness > 0.12:
        reaction_type = "power_on"
        summary = f"Strip turned ON (bri {before.brightness:.2f} -> {after.brightness:.2f})"
        confidence = 0.95
    elif delta_hue >= 25 and after.saturation >= 0.18:
        reaction_type = "color_change"
        summary = f"Colour change: RGB {before.rgb} -> {after.rgb} (Δ={delta_rgb:.1f}, hue={after.hue:.0f}°)"
        confidence = min(1.0, 0.5 + (delta_rgb / 120.0))
    elif delta_bri >= 0.18:
        reaction_type = "brightness_change"
        summary = f"Brightness shift: {before.brightness * 100:.0f}% -> {after.brightness * 100:.0f}%"
        confidence = min(1.0, 0.5 + (delta_bri * 1.5))
    else:
        reaction_type = "effect"
        summary = f"Reaction detected (Δ RGB {delta_rgb:.1f})"
        confidence = min(1.0, 0.4 + (delta_rgb / 100.0))

    return {
        "delta_rgb": round(delta_rgb, 2),
        "delta_hue": round(delta_hue, 1),
        "delta_bri": round(delta_bri, 3),
        "is_reaction": is_reaction,
        "reaction_type": reaction_type,
        "confidence": round(confidence, 2),
        "summary": summary,
    }


class CameraVerifier:
    """Thin OpenCV wrapper: open a camera, grab frames, analyse the window."""

    #: Cache of the most recent :meth:`probe_cameras_detailed` pass.
    _last_probes: list[CameraProbe] = []

    def __init__(self, index: int = 0) -> None:
        self.index = index
        self.capture = None
        self.samples: list[Sample] = []

    @staticmethod
    def available() -> bool:
        try:
            import cv2  # noqa: F401
        except Exception:
            return False
        return True

    @staticmethod
    def backend_candidates(preferred: str = "auto") -> list[tuple[str, int]]:
        """Ordered ``(name, code)`` capture backends with graceful fallback.

        Default order is DirectShow -> Media Foundation -> OpenCV default
        (``CAP_ANY``). Backends unavailable in this OpenCV build are
        skipped and duplicate backend codes are collapsed.
        """
        import cv2

        dshow = [("dshow", cv2.CAP_DSHOW)] if hasattr(cv2, "CAP_DSHOW") else []
        msmf = [("msmf", cv2.CAP_MSMF)] if hasattr(cv2, "CAP_MSMF") else []
        any_backend = [("any", int(getattr(cv2, "CAP_ANY", 0)))]

        pref = (preferred or "auto").strip().lower()
        if pref == "msmf":
            ordered = msmf + dshow + any_backend
        else:
            ordered = dshow + msmf + any_backend

        seen: set[int] = set()
        result: list[tuple[str, int]] = []
        for name, code in ordered:
            if code in seen:
                continue
            seen.add(code)
            result.append((name, code))
        return result

    @staticmethod
    def _create_capture(cv2, index: int, code: int):
        try:
            return cv2.VideoCapture(index, code)
        except TypeError:
            # Exotic builds without the two-argument constructor.
            return cv2.VideoCapture(index)

    @staticmethod
    def _read_probe_frames(capture, attempts: int = 3):
        """Read up to ``attempts`` frames; prefer a valid (non-black) one.

        Returns the first frame passing :func:`is_valid_camera_frame`, else
        the last readable frame (so callers can score a black feed), else
        ``None``.
        """
        fallback = None
        for _ in range(max(1, attempts)):
            try:
                ok, frame = capture.read()
            except Exception:
                break
            if not ok or frame is None or getattr(frame, "size", 0) == 0:
                break
            if is_valid_camera_frame(frame):
                return frame
            fallback = frame
        return fallback

    @classmethod
    def _measure_probe_motion(cls, cap, first_frame, delay_s: float = 0.18) -> float:
        """Return the mean absolute pixel difference between *first_frame* and a
        fresh capture taken after *delay_s* seconds.

        The function sleeps for *delay_s*, then reads up to two frames from *cap*.
        This forces DirectShow (and other back‑ends) to flush any stale buffers.
        If a fresh frame with the same shape as *first_frame* is obtained, the
        mean absolute difference is returned; otherwise 0.0 is returned.

        Any exception (e.g. read failure) results in a motion of 0.0.
        """
        import numpy as np
        try:
            # keep an immutable reference copy of the first frame
            ref = np.asarray(first_frame, dtype="float32").copy()
            time.sleep(delay_s)

            last = None
            for _ in range(2):                      # read at most two new frames
                ok, frame = cap.read()
                if not ok:
                    continue
                if frame.shape != ref.shape:
                    continue
                last = frame                       # keep the most recent matching frame

            if last is None:
                return 0.0

            cur = np.asarray(last, dtype="float32")
            return float(np.abs(cur - ref).mean())
        except Exception:
            return 0.0

    @classmethod
    def probe_cameras_detailed(
        cls, max_index: int = 6, preferred_backend: str = "auto"
    ) -> list[CameraProbe]:
        """Silently probe camera indices ``0..max_index-1`` and score each.

        A camera counts as valid only when a captured frame passes
        :func:`is_valid_camera_frame` (bright, textured, and textured in
        at least one channel), which rejects black/virtual feeds and flat
        solid‑color feeds (obsensor adapters, stale DSHOW devices) in
        favour of real webcams. Read latency is measured; stalled cameras
        (``read_ms > 500``) are heavily penalised so a 1000 ms device cannot
        outrank a fast 31‑62 ms camera.  Valid cameras are returned first,
        best score first; probing noise is suppressed.

        The returned ``CameraProbe`` objects now also contain a ``motion``
        estimate and an ``is_live`` flag.  Live cameras (motion > 0.05) are
        ranked before static ones, regardless of brightness.
        """
        if not cls.available():
            cls._last_probes = []
            return []
        import cv2

        backends = cls.backend_candidates(preferred_backend)
        results: list[CameraProbe] = []

        with suppress_opencv_noise():
            for idx in range(max(0, int(max_index))):
                best: CameraProbe | None = None
                for name, code in backends:
                    cap = None
                    try:
                        cap = cls._create_capture(cv2, idx, code)
                        if not cap.isOpened():
                            continue

                        # ---- read latency (only the frame read) ----
                        started = time.perf_counter()
                        frame = cls._read_probe_frames(cap)
                        read_ms = (time.perf_counter() - started) * 1000.0
                        if frame is None:
                            continue

                        # ---- basic statistics and validity ----
                        mean, std = frame_stats(frame)
                        valid = is_valid_camera_frame(frame)

                        # ---- motion detection (only for valid frames) ----
                        motion = 0.0
                        is_live = False
                        if valid:
                            motion = cls._measure_probe_motion(cap, frame)
                            is_live = motion > 0.05

                        # ---- scoring ----
                        score = mean if valid else -1.0
                        if valid and read_ms > 500.0:
                            score -= 1000.0

                        candidate = CameraProbe(
                            index=idx,
                            opened=True,
                            valid=valid,
                            mean=mean,
                            std=std,
                            backend=name,
                            score=score,
                            read_ms=read_ms,
                            motion=motion,
                            is_live=is_live,
                        )

                        # ---- pick the best backend for this index ----
                        if best is None:
                            best = candidate
                        else:
                            # (is_live, score, -read_ms) prefers live > higher score > lower latency
                            cur_key = (candidate.is_live, candidate.score, -candidate.read_ms)
                            best_key = (best.is_live, best.score, -best.read_ms)
                            if cur_key > best_key:
                                best = candidate

                        # stop after first valid backend (unless we want a live one later)
                        if valid:
                            # we still continue to check other backends because a later
                            # backend may be live while this one is static.
                            # break only if we already have a live candidate.
                            if best.is_live:
                                break
                    except Exception:
                        continue
                    finally:
                        if cap is not None:
                            try:
                                cap.release()
                            except Exception:
                                pass

                if best is not None:
                    results.append(best)

        # ---- ordering ----------------------------------------------------
        # live cameras first, then by descending score, then lower latency,
        # then brighter mean, finally by index to stabilise ordering.
        ordered_valid = sorted(
            (p for p in results if p.valid),
            key=lambda p: (not p.is_live, -p.score, p.read_ms, -p.mean, p.index),
        )
        ordered_invalid = [p for p in results if not p.valid]

        ordered = ordered_valid + ordered_invalid
        cls._last_probes = ordered
        return ordered

    @classmethod
    def probe_cameras(cls, max_index: int = 6) -> list[int]:
        """Return valid real-camera indices, best (brightest) first."""
        return [
            probe.index
            for probe in cls.probe_cameras_detailed(max_index=max_index)
            if probe.valid
        ]

    @classmethod
    def best_camera(cls, max_index: int = 6) -> CameraProbe | None:
        """Return the best valid :class:`CameraProbe`, or ``None``."""
        for probe in cls.probe_cameras_detailed(max_index=max_index):
            if probe.valid:
                return probe
        return None

    @classmethod
    def last_probe(cls, index: int) -> CameraProbe | None:
        """Cached details for ``index`` from the most recent probe pass."""
        for probe in cls._last_probes:
            if probe.index == index:
                return probe
        return None

    def open(self, backend: str = "auto") -> bool:
        """Open ``self.index`` with graceful backend fallback.

        Succeeds only when the camera delivers at least one valid
        (non-black) frame, so callers can rely on ``is_open`` meaning a
        real image is available. Probing noise is suppressed and every
        capture is released on every exit path.
        """
        import cv2

        self.close()
        for _name, code in self.backend_candidates(backend):
            cap = None
            try:
                with suppress_opencv_noise():
                    cap = self._create_capture(cv2, self.index, code)
                    if not cap.isOpened():
                        continue
                    frame = self._read_probe_frames(cap)
                if frame is not None and is_valid_camera_frame(frame):
                    self.capture = cap
                    return True
            except Exception:
                pass
            finally:
                if cap is not None and self.capture is not cap:
                    try:
                        cap.release()
                    except Exception:
                        pass
        return False

    def close(self) -> None:
        capture, self.capture = self.capture, None
        if capture is not None:
            capture.release()

    @property
    def is_open(self) -> bool:
        return self.capture is not None

    def read_rgb(self):
        """Return the current frame as an RGB array, or ``None``."""
        if self.capture is None:
            return None
        import cv2

        ok, frame = self.capture.read()
        if not ok:
            return None
        return cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)

    def sample(
        self,
        region: Sequence[float] = (0.3, 0.35, 0.7, 0.65),
        expected_rgb: tuple[int, int, int] | None = None,
        label: str = "",
        count: int = 1,
        sample_mode: str = "glow",
    ) -> Sample | None:
        """Average ``count`` grabs so a settling strip is measured fairly."""
        import numpy as np

        frames = []
        for _ in range(max(1, count)):
            frame = self.read_rgb()
            if frame is None:
                continue
            frames.append(frame.astype("float32"))
        if not frames:
            return None

        averaged = np.mean(np.stack(frames, axis=0), axis=0)
        result = analyse_region(averaged, region, expected_rgb, label, sample_mode=sample_mode)
        self.samples.append(result)
        return result

    def capture_burst_photos(
        self,
        save_dir: Path,
        count: int = 10,
        delay_ms: int = 150,
        region: Sequence[float] | None = None,
    ) -> list[Path]:
        """Capture consecutive full-res photos of the reaction for AI inspection."""
        import cv2
        import time

        save_dir.mkdir(parents=True, exist_ok=True)
        captured_paths: list[Path] = []

        if self.capture is None:
            return captured_paths

        for i in range(1, count + 1):
            ok, bgr_frame = self.capture.read()
            if not ok or bgr_frame is None:
                continue

            # Draw subtle ROI bounding box on saved evidence frame
            display_frame = bgr_frame.copy()
            if region:
                h, w = display_frame.shape[:2]
                x0, y0, x1, y1 = region
                p1 = (int(min(x0, x1) * w), int(min(y0, y1) * h))
                p2 = (int(max(x0, x1) * w), int(max(y0, y1) * h))
                cv2.rectangle(display_frame, p1, p2, (0, 255, 0), 2)

            file_path = save_dir / f"burst_{i:02d}.jpg"
            cv2.imwrite(str(file_path), display_frame)
            captured_paths.append(file_path)

            if i < count and delay_ms > 0:
                time.sleep(delay_ms / 1000.0)

        return captured_paths

    def record_reaction_video(
        self,
        save_path: Path,
        duration_s: float = 2.5,
        fps: int = 20,
    ) -> Path | None:
        """Record a 2-3 second video clip of the reaction area for dynamic effect analysis."""
        import cv2
        import time

        if self.capture is None:
            return None

        save_path.parent.mkdir(parents=True, exist_ok=True)
        ok, sample_frame = self.capture.read()
        if not ok or sample_frame is None:
            return None

        h, w = sample_frame.shape[:2]
        # MP4V / XVID codec
        fourcc = cv2.VideoWriter_fourcc(*"mp4v")
        writer = cv2.VideoWriter(str(save_path), fourcc, fps, (w, h))

        if not writer.isOpened():
            # Fallback codec
            fourcc = cv2.VideoWriter_fourcc(*"XVID")
            save_path = save_path.with_suffix(".avi")
            writer = cv2.VideoWriter(str(save_path), fourcc, fps, (w, h))

        if not writer.isOpened():
            return None

        start_time = time.time()
        end_time = start_time + duration_s
        frame_interval = 1.0 / fps

        try:
            while time.time() < end_time:
                t0 = time.time()
                ok, bgr = self.capture.read()
                if ok and bgr is not None:
                    writer.write(bgr)
                elapsed = time.time() - t0
                sleep_time = max(0.001, frame_interval - elapsed)
                time.sleep(sleep_time)
        finally:
            writer.release()

        return save_path if save_path.is_file() else None

    def clear(self) -> None:
        self.samples.clear()

