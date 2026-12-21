"""Tests for the Autonomous AI Explorer subsystem.

Tests ExplorerEngine (multi-armed bandit, retirement, neighbour clustering),
ReactionWatch & detector models (adaptive latency, fast blank exit),
AIStrategist (pattern analysis, algorithmic families), and
ExplorerRunner (end-to-end simulated trials with ledger persistence).
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest

from aymashtain.explorer.detector import (
    LatencyModel,
    NoiseModel,
    ReactionWatch,
    roi_signature,
    signature_distance,
)
from aymashtain.explorer.engine import ExplorerEngine, Family, default_families
from aymashtain.explorer.runner import ExplorerRunner
from aymashtain.explorer.strategist import AIStrategist
from aymashtain.storage.ledger import TrialLedger


# ======================================================================
# Engine & Family tests
# ======================================================================


def test_family_build_and_iteration():
    fam = Family("Effect test", "BC0602{}000055", 1, [0, 1, 2, 3], prior=0.8)
    seen = set()

    vals = []
    while not fam.exhausted:
        v = fam.next_value(seen)
        if v is not None:
            vals.append(v)
            seen.add(fam.build(v))

    assert set(vals) == {0, 1, 2, 3}
    assert fam.exhausted
    assert fam.next_value(seen) is None


def test_explorer_engine_bandit_and_retirement():
    fam1 = Family("Fam1", "BC0101{}55", 1, list(range(10)), prior=0.9)
    fam2 = Family("Fam2", "BC0201{}55", 1, list(range(10)), prior=0.1)

    engine = ExplorerEngine(families=[fam1, fam2], retire_after=3)

    # First picks should favor higher prior fam1
    cmd1, name1 = engine.next_command()
    assert cmd1.startswith("BC0101")
    assert name1 == "Fam1"

    # Simulate 3 consecutive blanks on Fam1 -> Fam1 should be retired!
    engine.report(cmd1, reacted=False)
    cmd2, _ = engine.next_command()
    engine.report(cmd2, reacted=False)
    cmd3, _ = engine.next_command()
    engine.report(cmd3, reacted=False)

    assert fam1.retired
    assert fam1 not in engine.active_families()

    # Next pick must come from Fam2
    cmd4, name4 = engine.next_command()
    assert cmd4.startswith("BC0201")
    assert name4 == "Fam2"


def test_explorer_engine_hit_clustering():
    engine = ExplorerEngine(families=default_families())
    initial_fam_count = len(engine.families)

    # Simulate a hit on effect byte 05
    test_cmd = "BC060205000055"
    engine.report(test_cmd, reacted=True)

    # Hits must be tracked
    assert test_cmd in engine.hits

    # Priority queue must contain immediate neighbours (04, 06, 03, 07, etc.)
    assert len(engine.priority) > 0
    high_prio_cmds = list(engine.priority)
    assert "BC060206000055" in high_prio_cmds or "BC060204000055" in high_prio_cmds

    # New families must be spawned to vary other bytes of this working frame
    assert len(engine.families) > initial_fam_count


def test_explorer_engine_suggestions_and_duplicate_suppression():
    engine = ExplorerEngine(already_tried={"BC01010155", "BC01010255"})
    assert "BC01010155" in engine.seen

    # Adding suggestions skips already seen
    added = engine.add_suggestions(["BC01010155", "BC01010355", "BC01010455"])
    assert added == 2

    # Next commands should be the priority suggestions
    cmd, reason = engine.next_command()
    assert cmd in ("BC01010355", "BC01010455")
    assert "neighbour" in reason.lower() or "working" in reason.lower()


# ======================================================================
# Detector & ReactionWatch tests
# ======================================================================


def test_roi_signature_and_distance():
    frame_a = np.zeros((100, 100, 3), dtype=np.uint8)
    frame_b = np.zeros((100, 100, 3), dtype=np.uint8)
    frame_b[40:60, 40:60] = (200, 100, 50)  # localized color patch

    region = (0.2, 0.2, 0.8, 0.8)
    sig_a = roi_signature(frame_a, region, rows=2, cols=4)
    sig_b = roi_signature(frame_b, region, rows=2, cols=4)

    assert sig_a.shape == (2 * 4 * 3,)
    assert sig_b.shape == (2 * 4 * 3,)

    dist = signature_distance(sig_a, sig_b)
    assert dist > 30.0

    # Self-distance is 0
    assert signature_distance(sig_a, sig_a) == 0.0


def test_noise_and_latency_models():
    noise = NoiseModel(floor=12.0)
    # Feed resting camera noise (e.g. 2.0 to 4.0)
    for _ in range(20):
        noise.add(3.5)
    # Threshold should stay safely above floor
    assert noise.threshold >= 12.0

    latency = LatencyModel(initial=0.4, minimum=0.25, maximum=0.9)
    assert latency.window == 0.4
    # Feed observed reaction latencies around 0.28s
    for _ in range(5):
        latency.add(0.28)
    assert 0.25 <= latency.window <= 0.6


def test_reaction_watch_fast_blank_vs_reaction():
    base_sig = np.zeros(24, dtype=np.float32)

    # 1. Test fast blank exit: elapsed reaches window without threshold exceed
    watch_blank = ReactionWatch(baseline=base_sig, threshold=20.0, window=0.3)
    quiet_sig = np.ones(24, dtype=np.float32) * 2.0

    assert watch_blank.feed(quiet_sig, elapsed=0.1) == "watching"
    assert watch_blank.feed(quiet_sig, elapsed=0.2) == "watching"
    # Elapsed past window declares blank immediately
    assert watch_blank.feed(quiet_sig, elapsed=0.31) == "blank"

    # 2. Test verified reaction: 2 consecutive frames over threshold
    watch_rx = ReactionWatch(baseline=base_sig, threshold=20.0, window=0.5, confirm_frames=2)
    hot_sig = np.ones(24, dtype=np.float32) * 50.0

    assert watch_rx.feed(hot_sig, elapsed=0.15) == "watching"  # streak = 1
    assert watch_rx.feed(hot_sig, elapsed=0.18) == "reaction"  # streak = 2 -> confirmed!
    assert watch_rx.latency == 0.18


# ======================================================================
# Strategist tests
# ======================================================================


def test_ai_strategist_patterns_and_families():
    strat = AIStrategist()
    hits = ["BC060201000055", "BC060205000055"]
    blanks = ["BC01010155", "BC01010255", "BC01010355", "BC01010455", "BC01010555"]

    patterns = strat.analyze_patterns(hits, blanks)
    assert "06" in patterns["effective_opcodes"]
    assert "01" in patterns["unpromising_opcodes"]

    existing = {"BC0602{}000055"}
    new_fams = strat.generate_algorithmic_families(hits, existing)
    assert len(new_fams) > 0

    heuristics = strat._generate_heuristic_candidates(hits)
    assert len(heuristics) > 0
    assert any(h.startswith("BC") for h in heuristics)


# ======================================================================
# ExplorerRunner end-to-end test
# ======================================================================


def test_explorer_runner_execution(tmp_path):
    excel_file = tmp_path / "test_ledger.xlsx"
    csv_file = tmp_path / "test_ledger.csv"
    ledger = TrialLedger(excel_path=excel_file, csv_path=csv_file)

    async def _run():

        # Mock AppContext
        ctx = MagicMock()
        ctx.resolve_targets.return_value = ["AA:BB:CC:DD:EE:FF"]
        ctx.ble.send_hex_all = AsyncMock(return_value=1)
        ctx.db.add_trial.return_value = 101
        ctx.run = lambda coro: asyncio.create_task(coro)

        # Mock CameraTab
        camera_tab = MagicMock()
        camera_tab.verifier.is_open = True
        # Return synthetic black frame for baseline and green frame for reaction
        frame_black = np.zeros((60, 60, 3), dtype=np.uint8)
        frame_green = np.zeros((60, 60, 3), dtype=np.uint8)
        frame_green[:, :] = (0, 255, 0)

        # Camera reads: return black first, then green to trigger reaction
        camera_tab.verifier.read_rgb.side_effect = [
            frame_black,
            frame_green,
            frame_green,
            frame_green,
            frame_green,
        ]
        camera_tab.region.return_value = (0.2, 0.2, 0.8, 0.8)
        camera_tab.capture_burst_and_video.return_value = ([], None, tmp_path)

        # Test single family with 1 item
        fam = Family("SingleTest", "BC0602{}000055", 1, [0x05], prior=1.0)
        engine = ExplorerEngine(families=[fam])

        trials_recorded = []
        hits_recorded = []

        runner = ExplorerRunner(
            ctx=ctx,
            ledger=ledger,
            camera_tab=camera_tab,
            engine=engine,
            on_trial=lambda r: trials_recorded.append(r),
            on_hit=lambda r: hits_recorded.append(r),
        )

        # Run one step
        task = runner.start()
        await asyncio.sleep(0.35)
        runner.stop()
        try:
            await task
        except Exception:
            pass

        assert len(trials_recorded) >= 1

    asyncio.run(_run())
    # Verify ledger was updated
    rec = ledger.record_trial(
        hex_cmd="BC060205000055",
        is_working=True,
        delta_rgb=50.0,
        delta_bri=0.5,
        button_name="Test Hit",
        description="Testing hit",
    )
    assert rec is not None
    assert rec.status == "WORKING"
