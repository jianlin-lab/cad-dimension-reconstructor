"""Hardware-gated task-book performance acceptance."""

from __future__ import annotations

import os
from pathlib import Path
import time

import pytest

from cad_reconstruct.pipeline import process_file
from tests.synthetic_cad import GeneratedDrawing


@pytest.mark.performance
def test_200_entity_full_pipeline_completes_within_one_second(
    performance_drawing: GeneratedDrawing, tmp_path: Path
) -> None:
    if os.environ.get("CAD_RECONSTRUCT_RUN_PERF") != "1":
        pytest.skip("run on the i7/16GB/SSD acceptance machine with CAD_RECONSTRUCT_RUN_PERF=1")

    # One unmeasured run avoids charging import, font discovery, and antivirus
    # first-touch costs to the algorithm while still timing full file I/O below.
    warmup = process_file(
        performance_drawing.path,
        tmp_path / "warmup-output.dxf",
        report_path=tmp_path / "warmup-report.json",
    )
    assert warmup.success, warmup.errors

    started = time.perf_counter()
    report = process_file(
        performance_drawing.path,
        tmp_path / "timed-output.dxf",
        report_path=tmp_path / "timed-report.json",
    )
    wall_seconds = time.perf_counter() - started

    assert report.success, report.errors
    assert report.total_entities == 200
    assert report.reconstructed_count == len(performance_drawing.expected)
    assert wall_seconds <= 1.000
    assert report.elapsed_seconds <= 1.000
