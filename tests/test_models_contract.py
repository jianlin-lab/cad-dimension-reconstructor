"""Stable dataclass and JSON contracts used by every delivery interface."""

from __future__ import annotations

import json
import math

import pytest

from cad_reconstruct.models import (
    DimensionResult,
    ProcessingOptions,
    ProcessingReport,
    Tolerance,
)


def test_dimension_result_to_dict_is_strict_json() -> None:
    result = DimensionResult(
        source_handles=["2F"],
        source_entity_type="DIMENSION",
        source_type="native",
        kind="linear",
        bbox=(1.0, 2.0, 11.0, 5.0),
        measurement_points=[(1.0, 2.0, 0.0), (11.0, 2.0, 0.0)],
        value=10.0,
        tolerance=Tolerance(
            upper=0.05, lower=-0.02, raw="+0.05/-0.02", notation="deviation"
        ),
        is_orphan=True,
        confidence=0.99,
    )
    payload = result.to_dict()

    assert payload["kind"] == "linear"
    assert payload["classification"] == "linear"
    assert payload["measurement"] == 10.0
    assert payload["native"] is True
    assert payload["bbox"] == [1.0, 2.0, 11.0, 5.0]
    assert payload["measurement_points"][1] == [11.0, 2.0, 0.0]
    assert payload["tolerance"]["lower"] == -0.02
    json.dumps(payload, allow_nan=False, ensure_ascii=False)


def test_non_finite_cad_values_do_not_produce_invalid_json() -> None:
    result = DimensionResult(
        bbox=(0.0, 0.0, math.inf, math.nan),
        measurement_points=[(math.nan, 0.0, 0.0)],
        value=math.inf,
    )
    encoded = json.dumps(result.to_dict(), allow_nan=False)
    assert "NaN" not in encoded
    assert "Infinity" not in encoded


def test_report_refresh_counts_and_dimensions_alias() -> None:
    orphan = DimensionResult(is_orphan=True, reconstructed_block="DIM_A")
    attached = DimensionResult(is_orphan=False, reconstructed_block=None)
    report = ProcessingReport(results=[orphan, attached], elapsed_seconds=0.125)
    report.refresh_counts()

    assert report.dimensions is report.results
    assert report.detected_count == 2
    assert report.orphan_count == 1
    assert report.reconstructed_count == 1
    assert report.duration_ms == pytest.approx(125.0)
    payload = report.to_dict()
    assert payload["dimensions"] == payload["results"]
    json.dumps(payload, allow_nan=False, ensure_ascii=False)


@pytest.mark.parametrize(
    ("kwargs", "message"),
    (
        ({"target_layer": "  "}, "target_layer"),
        ({"association_tolerance": -0.1}, "association_tolerance"),
        ({"cluster_radius_factor": 0}, "cluster_radius_factor"),
        ({"min_confidence": -0.01}, "min_confidence"),
        ({"min_confidence": 1.01}, "min_confidence"),
        ({"association_tolerance": math.nan}, "association_tolerance"),
        ({"association_tolerance": math.inf}, "association_tolerance"),
        ({"cluster_radius_factor": math.nan}, "cluster_radius_factor"),
        ({"cluster_radius_factor": math.inf}, "cluster_radius_factor"),
        ({"min_confidence": math.nan}, "min_confidence"),
        ({"min_confidence": math.inf}, "min_confidence"),
    ),
)
def test_processing_options_reject_unsafe_values(kwargs, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        ProcessingOptions(**kwargs)


def test_default_options_match_delivery_contract() -> None:
    options = ProcessingOptions()
    assert options.target_layer == "Dim_Reconstruct_Layer"
    assert options.orphan_only is True
    assert options.association_tolerance >= 0.0
    assert 0.0 <= options.min_confidence <= 1.0
