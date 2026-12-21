"""Autonomous AI Explorer Runner.

Orchestrates ExplorerEngine, ReactionWatch, AIStrategist, BleManager, CameraVerifier,
Local AI Analyzer, and TrialLedger in a variable-delay asynchronous loop:
- Blanks exit immediately (~250-300 ms) via adaptive ReactionWatch.
- Reactive commands trigger 10 burst photos, 2.5s video, and on-the-spot AI synthesis.
- Hits spawn neighbour clusters (+/-1, +/-2, +/-16) and cross-byte variation families.
- Hopeless hypothesis families are automatically retired after consecutive blanks.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..protocol import decode_hex_command
from ..storage.ledger import TrialLedger
from ..ui.context import AppContext
from ..vision import analyze_reaction, compute_burst_variance
from ..vision.camera import analyse_region
from .detector import LatencyModel, NoiseModel, ReactionWatch, roi_signature
from .engine import ExplorerEngine
from .strategist import AIStrategist

logger = logging.getLogger(__name__)


class ExplorerRunner:
    """Autonomous BLE command explorer engine loop."""

    def __init__(
        self,
        ctx: AppContext,
        ledger: TrialLedger,
        camera_tab: Any = None,
        engine: ExplorerEngine | None = None,
        strategist: AIStrategist | None = None,
        on_trial: Callable[[dict], None] | None = None,
        on_hit: Callable[[dict], None] | None = None,
        on_status: Callable[[str], None] | None = None,
        on_summary: Callable[[dict], None] | None = None,
    ) -> None:
        self.ctx = ctx
        self.ledger = ledger
        self.camera_tab = camera_tab
        self.engine = engine or ExplorerEngine(already_tried=ledger.already_tested_hexes())
        self.strategist = strategist or AIStrategist()
        self.noise_model = NoiseModel()
        self.latency_model = LatencyModel()

        self.on_trial = on_trial
        self.on_hit = on_hit
        self.on_status = on_status
        self.on_summary = on_summary

        self.running = False
        self._cancel = False
        self.blanks: list[str] = []
        self._task: asyncio.Task | None = None

    # ------------------------------------------------------------------
    # Lifecycle controls
    # ------------------------------------------------------------------

    def start(self) -> asyncio.Task | None:
        """Start autonomous exploration in the background."""
        if self.running:
            return self._task
        self.running = True
        self._cancel = False
        self._task = self.ctx.run(self._run_loop())
        return self._task

    def stop(self) -> None:
        """Signal runner to halt."""
        self._cancel = True
        self.running = False
        self._emit_status("Stopping AI Explorer...")

    def _emit_status(self, msg: str) -> None:
        if self.on_status:
            self.on_status(msg)

    # ------------------------------------------------------------------
    # Main loop
    # ------------------------------------------------------------------

    async def _run_loop(self) -> None:
        self._emit_status("Initializing AI Explorer & locking camera calibration...")
        self.ctx.log("explorer", "Autonomous AI Explorer started.")

        # Ensure camera is open and calibrated if tab is present
        if self.camera_tab is not None and not getattr(self.camera_tab.verifier, "is_open", False):
            try:
                await self.camera_tab.auto_adjust_to_strip()
            except Exception as exc:
                self.ctx.log("camera", f"Auto-adjust during startup: {exc}")

        region = self.camera_tab.region() if self.camera_tab else (0.3, 0.35, 0.7, 0.65)

        try:
            while not self._cancel:
                next_pick = self.engine.next_command()
                if next_pick is None:
                    # Search space dried up; generate new hypothesis families and suggestions
                    self._emit_status("Synthesizing new hypothesis families via AI Strategist...")
                    new_fams = self.strategist.generate_algorithmic_families(
                        self.engine.hits, self.engine._templates
                    )
                    for f in new_fams:
                        self.engine.add_family(f)

                    ai_suggs = self.strategist.query_ai_hypotheses(
                        self.engine.hits, self.blanks[-15:]
                    )
                    self.engine.add_suggestions(ai_suggs)

                    next_pick = self.engine.next_command()
                    if next_pick is None:
                        self._emit_status("Exploration complete: all hypotheses exhausted.")
                        break

                hex_cmd, reason = next_pick
                info = decode_hex_command(hex_cmd)

                # 1. Capture baseline signature
                baseline_frame = None
                baseline_sig = None
                if self.camera_tab and getattr(self.camera_tab.verifier, "is_open", False):
                    baseline_frame = self.camera_tab.verifier.read_rgb()
                    if baseline_frame is not None:
                        baseline_sig = roi_signature(baseline_frame, region)

                # 2. Transmit BLE command (<30ms)
                self._emit_status(f"Testing {hex_cmd} [{reason}]...")
                t0 = time.perf_counter()
                targets = self.ctx.resolve_targets()
                sent = await self.ctx.ble.send_hex_all(
                    hex_cmd, label="explorer", addresses=targets
                )

                # 3. Dynamic ReactionWatch loop (Variable Delay)
                reaction_detected = False
                reaction_latency: float | None = None
                peak_delta = 0.0
                post_frame = None

                if baseline_sig is not None and self.camera_tab and getattr(self.camera_tab.verifier, "is_open", False):
                    watch = ReactionWatch(
                        baseline=baseline_sig,
                        threshold=self.noise_model.threshold,
                        window=self.latency_model.window,
                        confirm_frames=2,
                    )

                    while True:
                        await asyncio.sleep(0.02)
                        elapsed = time.perf_counter() - t0
                        frame = self.camera_tab.verifier.read_rgb()
                        if frame is None:
                            if elapsed >= self.latency_model.window:
                                break
                            continue
                        post_frame = frame
                        sig = roi_signature(frame, region)
                        status = watch.feed(sig, elapsed)
                        if status == "reaction":
                            reaction_detected = True
                            reaction_latency = watch.latency or elapsed
                            peak_delta = watch.peak
                            break
                        elif status == "blank":
                            reaction_detected = False
                            peak_delta = watch.peak
                            break
                else:
                    # Fallback without camera
                    await asyncio.sleep(0.25)
                    peak_delta = 0.0

                elapsed_ms = (time.perf_counter() - t0) * 1000.0

                # 4. Handle Result
                if reaction_detected:
                    # REACTION HIT: strip reacted physically
                    self.latency_model.add(reaction_latency or (elapsed_ms / 1000.0))
                    self.engine.report(hex_cmd, reacted=True)
                    self._emit_status(
                        f"🟢 Reaction on {hex_cmd} in {elapsed_ms:.0f}ms! Capturing burst & video..."
                    )

                    # Burst photos & video evidence
                    burst_paths: list[Path] = []
                    video_path: Path | None = None
                    capture_folder: Path = Path()
                    if self.camera_tab:
                        try:
                            burst_paths, video_path, capture_folder = (
                                self.camera_tab.capture_burst_and_video(
                                    trial_index=len(self.ledger.records) + 1,
                                    hex_cmd=hex_cmd,
                                    count=10,
                                    video_duration_s=2.5,
                                )
                            )
                        except Exception as exc:
                            self.ctx.log("camera", f"Burst/video capture error: {exc}")

                    # Local AI synthesis on the spot
                    variance = compute_burst_variance(burst_paths)
                    self._emit_status(
                        f"🟢 {hex_cmd} → Analyzing reaction with Local AI on the spot..."
                    )

                    before_rgb = None
                    reaction_rgb = None
                    if baseline_frame is not None:
                        try:
                            before_s = analyse_region(baseline_frame, region)
                            before_rgb = before_s.rgb
                        except Exception:
                            pass
                    if post_frame is not None:
                        try:
                            react_s = analyse_region(post_frame, region)
                            reaction_rgb = react_s.rgb
                        except Exception:
                            pass

                    try:
                        ai_res = analyze_reaction(
                            hex_cmd=hex_cmd,
                            category=info.get("family", reason),
                            delta_rgb=peak_delta,
                            delta_bri=0.0,
                            before_rgb=before_rgb,
                            reaction_rgb=reaction_rgb,
                            burst_photos=burst_paths,
                            burst_variance=variance,
                            region=region,
                        )
                        button_name = ai_res.get("button_name", "")
                        description = ai_res.get("description", "")
                        ai_verdict = ai_res.get("ai_verdict", "")
                    except Exception as exc:
                        self.ctx.log("ai", f"Reaction analysis error: {exc}")
                        button_name = f"Effect {hex_cmd[-4:]}"
                        description = f"Physical reaction (Delta={peak_delta:.1f})"
                        ai_verdict = description

                    # Persistent Excel Ledger (.xlsx)
                    self.ledger.record_trial(
                        hex_cmd=hex_cmd,
                        is_working=True,
                        delta_rgb=peak_delta,
                        delta_bri=0.0,
                        button_name=button_name,
                        description=description,
                        burst_folder=str(capture_folder) if burst_paths else "",
                        video_path=str(video_path or ""),
                        ai_verdict=ai_verdict,
                        category=info.get("family", reason),
                    )

                    # Persistent SQLite
                    self.ctx.db.add_trial(
                        hex_cmd=hex_cmd,
                        sent=sent,
                        baseline_rgb=str(before_rgb or ""),
                        reaction_rgb=str(reaction_rgb or ""),
                        delta_rgb=peak_delta,
                        white_contamination=0.0,
                        brightness=0.0,
                        is_reaction=True,
                        reaction_type="active",
                        confidence=1.0,
                        note=button_name or description,
                    )

                    result_dict = {
                        "hex": hex_cmd,
                        "reason": reason,
                        "status": "WORKING",
                        "delta_rgb": round(peak_delta, 1),
                        "elapsed_ms": round(elapsed_ms, 0),
                        "button_name": button_name,
                        "description": description,
                        "burst_count": len(burst_paths),
                        "has_video": bool(video_path),
                        "camera_signal": f"🟢 Reaction (Δ={peak_delta:.1f})",
                        "reaction_rgb": reaction_rgb,
                    }
                    if self.on_hit:
                        self.on_hit(result_dict)
                    if self.on_trial:
                        self.on_trial(result_dict)

                else:
                    # BLANK: Fast Exit (~250-300ms total)
                    self.noise_model.add(peak_delta)
                    self.engine.report(hex_cmd, reacted=False)
                    self.blanks.append(hex_cmd)

                    # Record blank in Excel Ledger
                    self.ledger.record_trial(
                        hex_cmd=hex_cmd,
                        is_working=False,
                        delta_rgb=peak_delta,
                        delta_bri=0.0,
                        button_name="—",
                        description="No visible reaction detected (Blank)",
                        ai_verdict="Blank",
                        category=info.get("family", reason),
                    )

                    # Record blank in SQLite
                    self.ctx.db.add_trial(
                        hex_cmd=hex_cmd,
                        sent=sent,
                        baseline_rgb="",
                        reaction_rgb="",
                        delta_rgb=peak_delta,
                        white_contamination=0.0,
                        brightness=0.0,
                        is_reaction=False,
                        reaction_type="blank",
                        confidence=0.0,
                        note="Blank",
                    )

                    result_dict = {
                        "hex": hex_cmd,
                        "reason": reason,
                        "status": "NOT_WORKING",
                        "delta_rgb": round(peak_delta, 1),
                        "elapsed_ms": round(elapsed_ms, 0),
                        "button_name": "—",
                        "description": "No visible reaction detected (Blank)",
                        "burst_count": 0,
                        "has_video": False,
                        "camera_signal": f"⚪ Blank (Δ={peak_delta:.1f})",
                        "reaction_rgb": None,
                    }
                    if self.on_trial:
                        self.on_trial(result_dict)

                # Periodic injection of fresh AI hypotheses
                if self.engine.total % 25 == 0 or len(self.engine.active_families()) <= 2:
                    new_fams = self.strategist.generate_algorithmic_families(
                        self.engine.hits, self.engine._templates
                    )
                    for f in new_fams:
                        self.engine.add_family(f)
                    ai_suggs = self.strategist.query_ai_hypotheses(
                        self.engine.hits, self.blanks[-15:]
                    )
                    self.engine.add_suggestions(ai_suggs)

                # Report engine telemetry summary
                if self.on_summary:
                    summary = self.engine.summary()
                    summary["latency_window_ms"] = round(self.latency_model.window * 1000.0, 0)
                    summary["noise_threshold"] = round(self.noise_model.threshold, 1)
                    summary["last_cmd"] = hex_cmd
                    summary["last_reason"] = reason
                    summary["last_elapsed_ms"] = round(elapsed_ms, 0)
                    self.on_summary(summary)

                # Minimal gap before next BLE packet so controller buffer stays healthy
                await asyncio.sleep(0.03)

        except asyncio.CancelledError:
            self.ctx.log("explorer", "Explorer loop cancelled.")
        finally:
            self.running = False
            self._cancel = False
            self._emit_status("AI Explorer is idle.")
            if self.on_summary:
                summary = self.engine.summary()
                summary["latency_window_ms"] = round(self.latency_model.window * 1000.0, 0)
                summary["noise_threshold"] = round(self.noise_model.threshold, 1)
                self.on_summary(summary)
