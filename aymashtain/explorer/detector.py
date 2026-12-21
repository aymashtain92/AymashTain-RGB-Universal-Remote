"""Fast frame-based reaction detection for the explorer.

Instead of a fixed "hold" delay, the runner watches live camera frames
right after sending a command:

* The strip region is split into a small grid (2 x 8 cells) and the mean
  colour of each cell is the frame's *signature*. A grid catches chase /
  scroll effects that barely move the overall average.
* ``NoiseModel`` learns how much the signature wiggles when nothing is
  happening (camera noise, flicker) and sets the reaction threshold
  above that.
* ``ReactionWatch`` declares a reaction as soon as two frames in a row
  differ from the baseline by more than the threshold, and declares a
  blank as soon as the adaptive time window passes. That window is
  learned from real reaction latencies, so blanks cost only a few
  hundred milliseconds.
"""

from __future__ import annotations

from collections import deque

import numpy as np

GRID_ROWS = 2
GRID_COLS = 8


def roi_signature(frame, region, rows: int = GRID_ROWS, cols: int = GRID_COLS) -> np.ndarray:
    """Mean RGB per grid cell inside ``region`` -> flat float vector."""
    h, w = frame.shape[:2]
    x0, y0, x1, y1 = region
    left, right = sorted((int(x0 * w), int(x1 * w)))
    top, bottom = sorted((int(y0 * h), int(y1 * h)))
    right = max(right, left + cols)
    bottom = max(bottom, top + rows)
    patch = np.asarray(frame[top:bottom, left:right, :3], dtype=np.float32)
    ph, pw = patch.shape[:2]
    cells = []
    for r in range(rows):
        for c in range(cols):
            cell = patch[r * ph // rows: (r + 1) * ph // rows, c * pw // cols: (c + 1) * pw // cols]
            cells.append(cell.reshape(-1, 3).mean(axis=0) if cell.size else np.zeros(3, np.float32))
    return np.concatenate(cells)


def signature_distance(a: np.ndarray, b: np.ndarray) -> float:
    """Largest per-cell colour change (Euclidean RGB distance)."""
    diff = (a - b).reshape(-1, 3)
    return float(np.sqrt((diff * diff).sum(axis=1)).max())


class NoiseModel:
    """Learns the at-rest frame-to-frame wiggle and derives a threshold."""

    def __init__(self, floor: float = 14.0, window: int = 60) -> None:
        self.floor = floor
        self.samples: deque[float] = deque(maxlen=window)

    def add(self, distance: float) -> None:
        self.samples.append(distance)

    @property
    def threshold(self) -> float:
        if len(self.samples) < 4:
            return self.floor * 1.5
        values = sorted(self.samples)
        p95 = values[int(0.95 * (len(values) - 1))]
        return max(self.floor, p95 * 2.5 + 4.0)


class LatencyModel:
    """Learns how long the strip takes to visibly react after a send."""

    def __init__(self, initial: float = 0.45, minimum: float = 0.25, maximum: float = 0.9) -> None:
        self.samples: deque[float] = deque(maxlen=40)
        self.initial = initial
        self.minimum = minimum
        self.maximum = maximum

    def add(self, seconds: float) -> None:
        self.samples.append(seconds)

    @property
    def window(self) -> float:
        if len(self.samples) < 3:
            return self.initial
        values = sorted(self.samples)
        p90 = values[int(0.9 * (len(values) - 1))]
        return min(self.maximum, max(self.minimum, p90 * 1.5 + 0.08))


class ReactionWatch:
    """Feed frames after a send; tells you reaction / blank / keep watching."""

    def __init__(self, baseline: np.ndarray, threshold: float, window: float, confirm_frames: int = 2) -> None:
        self.baseline = baseline
        self.threshold = threshold
        self.window = window
        self.confirm_frames = confirm_frames
        self._streak = 0
        self.peak = 0.0
        self.latency: float | None = None

    def feed(self, signature: np.ndarray, elapsed: float) -> str:
        """Return ``"reaction"``, ``"blank"`` or ``"watching"``."""
        distance = signature_distance(signature, self.baseline)
        self.peak = max(self.peak, distance)
        if distance > self.threshold:
            self._streak += 1
            if self._streak >= self.confirm_frames:
                self.latency = elapsed
                return "reaction"
        else:
            self._streak = 0
        if elapsed >= self.window:
            return "blank"
        return "watching"
