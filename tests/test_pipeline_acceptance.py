"""Black-box acceptance of recognition, extraction, and reconstruction."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Dict

import ezdxf
import pytest

from cad_reconstruct.models import DimensionResult, ProcessingOptions
from cad_reconstruct.pipeline import process_file
from tests.synthetic_cad import (
    ATTACHED_LAYER,
    INTERFERENCE_LAYER,
    TARGET_LAYER,
    ExpectedDimension,
    GeneratedDrawing,
)


def _by_handle(report) -> Dict[str, DimensionResult]:
    indexed: Dict[str, DimensionResult] = {}
    for result in report.results:
        for handle in result.source_handles:
            if handle in indexed:
                raise AssertionError("source handle %s appears in multiple results" % handle)
            indexed[handle] = result
    return indexed


def _assert_semantics(
    expected: ExpectedDimension, result: DimensionResult
) -> None:
    assert result.kind == expected.kind
    assert result.is_orphan is expected.is_orphan
    assert result.value == pytest.approx(expected.value, rel=1e-6, abs=1e-6)
    assert len(result.bbox) == 4
    assert all(math.isfinite(value) for value in result.bbox)
    min_x, min_y, max_x, max_y = result.bbox
    assert min_x <= max_x
    assert min_y <= max_y
    assert len(result.measurement_points) >= expected.minimum_measurement_points
    assert result.metadata["output_layer"] == TARGET_LAYER
    assert len(result.metadata["point_roles"]) == len(result.measurement_points)
    assert all(
        len(point) == 3 and all(math.isfinite(value) for value in point)
        for point in result.measurement_points
    )
    assert 0.0 <= result.confidence <= 1.0
    if expected.tolerance_upper is not None:
        assert result.tolerance is not None
        assert result.tolerance.upper == pytest.approx(expected.tolerance_upper)
        assert result.tolerance.lower == pytest.approx(expected.tolerance_lower)


def test_five_types_bbox_value_tolerance_points_and_orphan_judgement(
    five_type_drawing: GeneratedDrawing, tmp_path: Path
) -> None:
    output = tmp_path / "five-types-output.dxf"
    report_path = tmp_path / "five-types-report.json"
    options = ProcessingOptions(association_tolerance=0.10)

    report = process_file(
        five_type_drawing.path,
        output,
        options=options,
        report_path=report_path,
    )

    assert report.success, report.errors
    assert output.is_file() and output.stat().st_size > 0
    orphan_truth = [item for item in five_type_drawing.expected if item.is_orphan]
    assert report.detected_count == len(orphan_truth)
    assert len(report.results) == len(orphan_truth)
    assert report.orphan_count == 5
    assert report.reconstructed_count == 5
    assert not report.errors

    actual = _by_handle(report)
    assert set(actual) == {item.handle for item in orphan_truth}
    for expected in orphan_truth:
        _assert_semantics(expected, actual[expected.handle])
        assert actual[expected.handle].reconstructed_block

    assert {item.kind for item in report.results if item.is_orphan} == {
        "linear",
        "radius",
        "diameter",
        "angular",
        "ordinate",
    }


def test_report_path_contains_same_strict_json_as_dataclass(
    five_type_drawing: GeneratedDrawing, tmp_path: Path
) -> None:
    output = tmp_path / "reported-output.dxf"
    report_path = tmp_path / "reported-output.json"
    report = process_file(five_type_drawing.path, output, report_path=report_path)

    assert report.success, report.errors
    assert report_path.is_file()
    with report_path.open("r", encoding="utf-8") as stream:
        on_disk = json.load(stream)
    assert on_disk == report.to_dict()
    json.dumps(on_disk, allow_nan=False, ensure_ascii=False)


def test_reconstructed_objects_are_unique_blocks_on_target_layer(
    five_type_drawing: GeneratedDrawing, tmp_path: Path
) -> None:
    output = tmp_path / "block-output.dxf"
    report = process_file(five_type_drawing.path, output)
    assert report.success, report.errors

    document = ezdxf.readfile(str(output))
    assert TARGET_LAYER in document.layers
    reconstructed_names = {
        item.reconstructed_block for item in report.results if item.reconstructed_block
    }
    assert len(reconstructed_names) == 5

    references = [
        entity
        for entity in document.modelspace().query("INSERT")
        if entity.dxf.name in reconstructed_names
    ]
    assert len(references) == 5
    assert {entity.dxf.name for entity in references} == reconstructed_names
    assert all(entity.dxf.layer == TARGET_LAYER for entity in references)

    for block_name in reconstructed_names:
        block = document.blocks.get(block_name)
        members = [entity for entity in block if entity.dxftype() != "ENDBLK"]
        assert members, "reconstructed block %s is empty" % block_name
        assert all(entity.dxf.layer == TARGET_LAYER for entity in members)


def test_attached_dimension_and_interference_are_not_modified(
    five_type_drawing: GeneratedDrawing, tmp_path: Path
) -> None:
    output = tmp_path / "preservation-output.dxf"
    source = ezdxf.readfile(str(five_type_drawing.path))
    source_interference = [
        entity
        for entity in source.modelspace()
        if getattr(entity.dxf, "layer", "0") == INTERFERENCE_LAYER
    ]
    attached_truth = next(item for item in five_type_drawing.expected if not item.is_orphan)

    report = process_file(five_type_drawing.path, output)
    assert report.success, report.errors
    document = ezdxf.readfile(str(output))

    output_interference = [
        entity
        for entity in document.modelspace()
        if getattr(entity.dxf, "layer", "0") == INTERFERENCE_LAYER
    ]
    assert len(output_interference) == len(source_interference)
    assert [entity.dxftype() for entity in output_interference] == [
        entity.dxftype() for entity in source_interference
    ]

    attached = document.entitydb.get(attached_truth.handle)
    assert attached is not None and attached.is_alive
    assert attached.dxftype() == "DIMENSION"
    assert attached.dxf.layer == ATTACHED_LAYER


def test_plain_number_and_single_part_line_are_not_a_dimension(tmp_path: Path) -> None:
    source = tmp_path / "ordinary-note.dxf"
    output = tmp_path / "ordinary-note-output.dxf"
    document = ezdxf.new("R2010", setup=True)
    modelspace = document.modelspace()
    modelspace.add_line((0, 0), (100, 0), dxfattribs={"layer": "PART"})
    modelspace.add_text(
        "125",
        height=3.0,
        dxfattribs={"layer": "PART", "insert": (50, 2)},
    )
    document.saveas(str(source))

    report = process_file(source, output)

    assert report.success, report.errors
    assert report.detected_count == 0
    reopened = ezdxf.readfile(str(output))
    assert [entity.dxftype() for entity in reopened.modelspace()] == ["LINE", "TEXT"]


def test_dimension_attached_to_insert_geometry_is_not_reconstructed(
    tmp_path: Path,
) -> None:
    source = tmp_path / "insert-association.dxf"
    output = tmp_path / "insert-association-output.dxf"
    document = ezdxf.new("R2010", setup=True)
    block = document.blocks.new("PART_FEATURE")
    block.add_line((0, 0), (40, 0))
    modelspace = document.modelspace()
    modelspace.add_blockref("PART_FEATURE", (100, 100))
    dimension = modelspace.add_linear_dim(
        base=(100, 110),
        p1=(100, 100),
        p2=(140, 100),
        dimstyle="EZDXF",
    )
    dimension.render()
    handle = str(dimension.dimension.dxf.handle)
    document.saveas(str(source))

    report = process_file(source, output)

    assert report.success, report.errors
    assert report.detected_count == 0
    reopened = ezdxf.readfile(str(output))
    attached = reopened.entitydb.get(handle)
    assert attached is not None and attached.is_alive
    assert attached.dxftype() == "DIMENSION"


def test_ordinary_numeric_block_is_not_a_dimension(tmp_path: Path) -> None:
    source = tmp_path / "ordinary-block.dxf"
    output = tmp_path / "ordinary-block-output.dxf"
    document = ezdxf.new("R2010", setup=True)
    block = document.blocks.new("VALVE_TAG")
    block.add_line((0, 0), (10, 0))
    block.add_text("10", height=2.5, dxfattribs={"insert": (4, 1)})
    insert = document.modelspace().add_blockref("VALVE_TAG", (25, 30))
    handle = str(insert.dxf.handle)
    document.saveas(str(source))

    report = process_file(source, output)

    assert report.success, report.errors
    assert report.detected_count == 0
    reopened = ezdxf.readfile(str(output))
    preserved = reopened.entitydb.get(handle)
    assert preserved is not None and preserved.is_alive
    assert preserved.dxftype() == "INSERT"
    assert preserved.dxf.name == "VALVE_TAG"


def test_dimension_block_with_extension_dictionary_is_skipped_fail_closed(
    tmp_path: Path,
) -> None:
    source = tmp_path / "protected-dimension-block.dxf"
    output = tmp_path / "protected-dimension-block-output.dxf"
    document = ezdxf.new("R2010", setup=True)
    block = document.blocks.new("DIM_LINEAR_PROTECTED")
    block.add_line((0, 0), (10, 0))
    block.add_line((0, -3), (0, 1))
    block.add_line((10, -3), (10, 1))
    block.add_text("10", height=2, dxfattribs={"insert": (3, 2)})
    block_record = block.block_record
    block_dictionary = block.block.new_extension_dict()
    block_dictionary.add_xrecord("BLOCK_META").reset([(1, "keep-block"), (70, 7)])
    record_dictionary = block_record.new_extension_dict()
    record_dictionary.add_xrecord("RECORD_META").reset(
        [(1, "keep-record"), (70, 9)]
    )
    insert = document.modelspace().add_blockref(
        "DIM_LINEAR_PROTECTED",
        (100, 100),
    )
    handle = str(insert.dxf.handle)
    document.saveas(str(source))

    report = process_file(source, output)

    assert report.success, report.errors
    assert report.detected_count == 0
    assert report.reconstructed_count == 0
    assert report.skipped_count == 1
    assert report.warnings and "扩展字典" in report.warnings[0]
    assert report.skipped_candidates == [
        {
            "source_handle": handle,
            "block_name": "DIM_LINEAR_PROTECTED",
            "reason_code": "protected_extension_dictionary",
            "protected_owners": ["BLOCK", "BLOCK_RECORD"],
            "reason": report.warnings[0],
        }
    ]

    reopened = ezdxf.readfile(str(output))
    preserved = reopened.entitydb.get(handle)
    assert preserved is not None and preserved.is_alive
    assert preserved.dxf.name == "DIM_LINEAR_PROTECTED"
    assert not any(
        item.dxf.name.upper().startswith("DIM_RECON_")
        for item in reopened.modelspace().query("INSERT")
    )
    reopened_block = reopened.blocks.get("DIM_LINEAR_PROTECTED")
    for owner, key, expected in (
        (reopened_block.block, "BLOCK_META", "keep-block"),
        (reopened_block.block_record, "RECORD_META", "keep-record"),
    ):
        assert owner.has_extension_dict
        extension = owner.get_extension_dict()
        assert key in extension
        assert list(extension[key].tags)[0].value == expected


def test_numeric_table_cell_is_not_an_exploded_dimension(tmp_path: Path) -> None:
    source = tmp_path / "numeric-table.dxf"
    output = tmp_path / "numeric-table-output.dxf"
    document = ezdxf.new("R2010", setup=True)
    modelspace = document.modelspace()
    frame = modelspace.add_lwpolyline(
        [(0, 0), (10, 0), (10, 4), (0, 4)],
        close=True,
        dxfattribs={"layer": "TABLE"},
    )
    text = modelspace.add_text(
        "10",
        height=2.0,
        dxfattribs={"layer": "TABLE", "insert": (4, 1)},
    )
    handles = (str(frame.dxf.handle), str(text.dxf.handle))
    document.saveas(str(source))

    report = process_file(source, output)

    assert report.success, report.errors
    assert report.detected_count == 0
    reopened = ezdxf.readfile(str(output))
    assert all(
        reopened.entitydb.get(handle) is not None
        and reopened.entitydb.get(handle).is_alive
        for handle in handles
    )


def test_numeric_u_shaped_part_profile_is_not_a_dimension(tmp_path: Path) -> None:
    source = tmp_path / "numeric-u-profile.dxf"
    output = tmp_path / "numeric-u-profile-output.dxf"
    document = ezdxf.new("R2010", setup=True)
    document.layers.add("PART")
    modelspace = document.modelspace()
    entities = [
        modelspace.add_line((0, 0), (10, 0), dxfattribs={"layer": "PART"}),
        # The side walls cross the baseline by a small drafting tolerance;
        # crossing alone must not turn an ordinary open profile into a dimension.
        modelspace.add_line((0, -0.1), (0, 4), dxfattribs={"layer": "PART"}),
        modelspace.add_line((10, -0.1), (10, 4), dxfattribs={"layer": "PART"}),
        modelspace.add_text(
            "10", height=1, dxfattribs={"layer": "PART", "insert": (4, 2)}
        ),
    ]
    handles = [str(entity.dxf.handle) for entity in entities]
    document.saveas(str(source))

    report = process_file(source, output)

    assert report.success, report.errors
    assert report.detected_count == 0
    reopened = ezdxf.readfile(str(output))
    assert all(
        reopened.entitydb.get(handle) is not None
        and reopened.entitydb.get(handle).is_alive
        for handle in handles
    )


def test_small_square_features_are_not_dimension_arrows(tmp_path: Path) -> None:
    source = tmp_path / "square-end-features.dxf"
    output = tmp_path / "square-end-features-output.dxf"
    document = ezdxf.new("R2010", setup=True)
    document.layers.add("PART")
    modelspace = document.modelspace()
    entities = [
        modelspace.add_line((0, 0), (10, 0), dxfattribs={"layer": "PART"}),
        modelspace.add_lwpolyline(
            [(-0.5, -0.5), (0.5, -0.5), (0.5, 0.5), (-0.5, 0.5)],
            close=True,
            dxfattribs={"layer": "PART"},
        ),
        modelspace.add_lwpolyline(
            [(9.5, -0.5), (10.5, -0.5), (10.5, 0.5), (9.5, 0.5)],
            close=True,
            dxfattribs={"layer": "PART"},
        ),
        modelspace.add_text(
            "10", height=1, dxfattribs={"layer": "PART", "insert": (4, 2)}
        ),
    ]
    handles = [str(entity.dxf.handle) for entity in entities]
    document.saveas(str(source))

    report = process_file(source, output)

    assert report.success, report.errors
    assert report.detected_count == 0
    reopened = ezdxf.readfile(str(output))
    assert all(
        reopened.entitydb.get(handle) is not None
        and reopened.entitydb.get(handle).is_alive
        for handle in handles
    )


def test_five_exploded_dimension_types_are_detected_and_reconstructed(
    tmp_path: Path,
) -> None:
    source = tmp_path / "five-exploded.dxf"
    output = tmp_path / "five-exploded-output.dxf"
    document = ezdxf.new("R2010", setup=True)
    document.layers.add("DIMS")
    document.layers.add("PART")
    modelspace = document.modelspace()

    # Linear: dimension line plus two extension lines.
    modelspace.add_line((0, 0), (10, 0), dxfattribs={"layer": "DIMS"})
    modelspace.add_line((0, -3), (0, 1), dxfattribs={"layer": "DIMS"})
    modelspace.add_line((10, -3), (10, 1), dxfattribs={"layer": "DIMS"})
    modelspace.add_text("10", height=2, dxfattribs={"layer": "DIMS", "insert": (3, 2)})

    # Radius and diameter: the PART circles provide context but sit 0.5 away
    # from the dimension endpoints, so a 0.1 association tolerance is orphan.
    modelspace.add_circle((150, 0), 10, dxfattribs={"layer": "PART"})
    modelspace.add_line((150, 0), (160.5, 0), dxfattribs={"layer": "DIMS"})
    modelspace.add_text("R10", height=2, dxfattribs={"layer": "DIMS", "insert": (153, 2)})
    modelspace.add_circle((300, 0), 10, dxfattribs={"layer": "PART"})
    modelspace.add_line((289.5, 0), (310.5, 0), dxfattribs={"layer": "DIMS"})
    modelspace.add_text("%%c20", height=2, dxfattribs={"layer": "DIMS", "insert": (297, 2)})

    # Angular: two rays, one dimension arc and explicit degree text.
    modelspace.add_line((450, 0), (470, 0), dxfattribs={"layer": "DIMS"})
    modelspace.add_line((450, 0), (464.142, 14.142), dxfattribs={"layer": "DIMS"})
    modelspace.add_arc((450, 0), 10, 0, 45, dxfattribs={"layer": "DIMS"})
    modelspace.add_text("45%%d", height=2, dxfattribs={"layer": "DIMS", "insert": (456, 6)})

    # Ordinate: a two-segment dogleg and explicit X prefix.
    modelspace.add_line((600, 0), (615, 0), dxfattribs={"layer": "DIMS"})
    modelspace.add_line((615, 0), (615, 8), dxfattribs={"layer": "DIMS"})
    modelspace.add_text("X=15", height=2, dxfattribs={"layer": "DIMS", "insert": (607, 3)})
    document.saveas(str(source))

    report = process_file(
        source,
        output,
        options=ProcessingOptions(association_tolerance=0.1),
    )

    assert report.success, report.errors
    assert {item.kind for item in report.results} == {
        "linear",
        "radius",
        "diameter",
        "angular",
        "ordinate",
    }
    assert len(report.results) == 5
    assert all(item.source_type == "exploded" for item in report.results)
    assert all(
        len(item.metadata["point_roles"]) == len(item.measurement_points)
        for item in report.results
    )
    assert all(item.reconstructed_block for item in report.results)
    assert report.reconstructed_count == 5


def test_existing_dimension_block_is_detected_without_nested_replacement(
    tmp_path: Path,
) -> None:
    source = tmp_path / "dimension-block.dxf"
    output = tmp_path / "dimension-block-output.dxf"
    document = ezdxf.new("R2010", setup=True)
    block = document.blocks.new("DIM_LINEAR_TAG")
    block.add_line((0, 0), (10, 0))
    block.add_line((0, -3), (0, 1))
    block.add_line((10, -3), (10, 1))
    block.add_text("10", height=2, dxfattribs={"insert": (3, 2)})
    insert = document.modelspace().add_blockref("DIM_LINEAR_TAG", (100, 100))
    source_handle = str(insert.dxf.handle)
    document.saveas(str(source))

    report = process_file(source, output)

    assert report.success, report.errors
    assert len(report.results) == 1
    result = report.results[0]
    assert result.source_type == "block"
    assert result.kind == "linear"
    assert result.source_handles == [source_handle]
    assert result.reconstructed_block
    reopened = ezdxf.readfile(str(output))
    replacement = reopened.entitydb.get(source_handle)
    assert replacement is not None and replacement.is_alive
    assert replacement.dxftype() == "INSERT"
    assert replacement.dxf.name == result.reconstructed_block
    assert replacement.dxf.layer == TARGET_LAYER


def test_existing_dimension_block_definition_metadata_is_preserved(
    tmp_path: Path,
) -> None:
    source = tmp_path / "dimension-block-metadata.dxf"
    output = tmp_path / "dimension-block-metadata-output.dxf"
    document = ezdxf.new("R2018", setup=True)
    block = document.blocks.new("DIM_LINEAR_META", base_point=(2, 3))
    block.units = 4
    block.can_explode = False
    block.scale_uniformly = True
    block.block.dxf.description = "critical metadata"
    block.block.dxf.flags = 64
    document.appids.add("CAD_RECON_META")
    block.block.set_xdata("CAD_RECON_META", [(1000, "block-xdata")])
    block.block_record.set_xdata("CAD_RECON_META", [(1000, "record-xdata")])
    block.add_line((0, 0), (10, 0))
    block.add_line((0, -3), (0, 1))
    block.add_line((10, -3), (10, 1))
    block.add_text("10", height=2, dxfattribs={"insert": (3, 2)})
    document.modelspace().add_blockref("DIM_LINEAR_META", (100, 100))
    document.saveas(str(source))

    report = process_file(source, output)

    assert report.success, report.errors
    assert report.reconstructed_count == 1
    reopened = ezdxf.readfile(str(output))
    cloned = reopened.blocks.get(report.results[0].reconstructed_block)
    assert tuple(cloned.base_point) == pytest.approx((2.0, 3.0, 0.0))
    assert cloned.units == 4
    assert cloned.can_explode is False
    assert cloned.scale_uniformly is True
    assert cloned.block.dxf.description == "critical metadata"
    assert cloned.block.dxf.flags == 64
    assert [tag.value for tag in cloned.block.get_xdata("CAD_RECON_META")] == [
        "block-xdata"
    ]
    assert [tag.value for tag in cloned.block_record.get_xdata("CAD_RECON_META")] == [
        "record-xdata"
    ]


def test_radial_dimension_requires_matching_circle_not_crossing_line(
    tmp_path: Path,
) -> None:
    source = tmp_path / "radial-topology.dxf"
    output = tmp_path / "radial-topology-output.dxf"
    document = ezdxf.new("R2010", setup=True)
    modelspace = document.modelspace()
    dimension = modelspace.add_radius_dim(
        center=(0, 0),
        radius=10,
        angle=0,
        dimstyle="EZ_RADIUS",
    )
    dimension.render()
    # This line crosses the radius definition point but is not the circular
    # feature required to prove a radial dimension is attached.
    modelspace.add_line((10, -2), (10, 2))
    document.saveas(str(source))

    report = process_file(
        source,
        output,
        options=ProcessingOptions(association_tolerance=0.01, orphan_only=False),
    )

    assert report.success, report.errors
    assert len(report.results) == 1
    assert report.results[0].kind == "radius"
    assert report.results[0].is_orphan is True


def test_native_display_scale_and_explicit_override_value_are_reported(
    tmp_path: Path,
) -> None:
    source = tmp_path / "native-values.dxf"
    output = tmp_path / "native-values-output.dxf"
    document = ezdxf.new("R2010", setup=True)
    modelspace = document.modelspace()
    scaled = modelspace.add_linear_dim(
        base=(0, 8),
        p1=(0, 0),
        p2=(10, 0),
        dimstyle="EZDXF",
        override={"dimlfac": 2.0},
    )
    scaled.render()
    overridden = modelspace.add_linear_dim(
        base=(100, 8),
        p1=(100, 0),
        p2=(110, 0),
        dimstyle="EZDXF",
    )
    overridden.dimension.dxf.text = "12.50"
    overridden.render()
    scaled_handle = str(scaled.dimension.dxf.handle)
    override_handle = str(overridden.dimension.dxf.handle)
    document.saveas(str(source))

    report = process_file(source, output)

    assert report.success, report.errors
    actual = _by_handle(report)
    assert actual[scaled_handle].value == pytest.approx(20.0)
    assert actual[override_handle].value == pytest.approx(12.5)
    assert actual[scaled_handle].metadata["raw_measurement"] == pytest.approx(10.0)


def test_existing_target_layer_geometry_can_prove_attachment(tmp_path: Path) -> None:
    source = tmp_path / "existing-target-layer.dxf"
    output = tmp_path / "existing-target-layer-output.dxf"
    document = ezdxf.new("R2010", setup=True)
    document.layers.add(TARGET_LAYER)
    modelspace = document.modelspace()
    modelspace.add_line((0, 0), (10, 0), dxfattribs={"layer": TARGET_LAYER})
    dimension = modelspace.add_linear_dim(
        base=(0, 8),
        p1=(0, 0),
        p2=(10, 0),
        dimstyle="EZDXF",
    )
    dimension.render()
    handle = str(dimension.dimension.dxf.handle)
    document.saveas(str(source))

    report = process_file(source, output)

    assert report.success, report.errors
    assert report.detected_count == 0
    reopened = ezdxf.readfile(str(output))
    preserved = reopened.entitydb.get(handle)
    assert preserved is not None and preserved.is_alive
    assert preserved.dxftype() == "DIMENSION"


def test_radial_attachment_uses_raw_geometry_when_display_is_scaled(
    tmp_path: Path,
) -> None:
    source = tmp_path / "scaled-radial-attachment.dxf"
    output = tmp_path / "scaled-radial-attachment-output.dxf"
    document = ezdxf.new("R2010", setup=True)
    modelspace = document.modelspace()
    dimension = modelspace.add_radius_dim(
        center=(0, 0),
        radius=10,
        angle=0,
        dimstyle="EZ_RADIUS",
        override={"dimlfac": 2.0},
    )
    dimension.render()
    modelspace.add_circle((0, 0), 10)
    document.saveas(str(source))

    report = process_file(
        source,
        output,
        options=ProcessingOptions(association_tolerance=0.01, orphan_only=False),
    )

    assert report.success, report.errors
    assert len(report.results) == 1
    result = report.results[0]
    assert result.kind == "radius"
    assert result.is_orphan is False
    assert result.value == pytest.approx(20.0)
    assert result.metadata["raw_measurement"] == pytest.approx(10.0)


def test_processing_reconstructed_output_is_idempotent(
    five_type_drawing: GeneratedDrawing, tmp_path: Path
) -> None:
    first_output = tmp_path / "first-pass.dxf"
    second_output = tmp_path / "second-pass.dxf"
    first = process_file(five_type_drawing.path, first_output)
    assert first.success, first.errors
    before = ezdxf.readfile(str(first_output))
    block_count = len(list(before.blocks))

    second = process_file(first_output, second_output)

    assert second.success, second.errors
    assert second.detected_count == 0
    assert second.reconstructed_count == 0
    after = ezdxf.readfile(str(second_output))
    assert len(list(after.blocks)) == block_count


def test_reconstruction_preserves_bylayer_effective_color_and_linetype(
    tmp_path: Path,
) -> None:
    source = tmp_path / "bylayer-style.dxf"
    output = tmp_path / "bylayer-style-output.dxf"
    document = ezdxf.new("R2010", setup=True)
    document.layers.add("DASH_RED", color=1, linetype="DASHED")
    block = document.blocks.new("DIM_LINEAR_STYLE")
    attributes = {"layer": "DASH_RED", "color": 256, "linetype": "BYLAYER"}
    block.add_line((0, 0), (10, 0), dxfattribs=attributes)
    block.add_line((0, -3), (0, 1), dxfattribs=attributes)
    block.add_line((10, -3), (10, 1), dxfattribs=attributes)
    block.add_text("10", height=2, dxfattribs={**attributes, "insert": (3, 2)})
    document.modelspace().add_blockref(
        "DIM_LINEAR_STYLE",
        (100, 100),
        dxfattribs=attributes,
    )
    document.saveas(str(source))

    report = process_file(source, output)

    assert report.success, report.errors
    assert len(report.results) == 1
    reopened = ezdxf.readfile(str(output))
    replacement = next(
        entity
        for entity in reopened.modelspace().query("INSERT")
        if entity.dxf.name == report.results[0].reconstructed_block
    )
    assert replacement.dxf.layer == TARGET_LAYER
    assert replacement.dxf.color == 1
    assert replacement.dxf.linetype == "DASHED"
    members = list(reopened.blocks.get(replacement.dxf.name))
    lines = [entity for entity in members if entity.dxftype() == "LINE"]
    assert lines
    assert all(entity.dxf.layer == TARGET_LAYER for entity in lines)
    assert all(entity.dxf.color == 1 for entity in lines)
    assert all(entity.dxf.linetype == "DASHED" for entity in lines)


def test_native_dimension_virtual_layer_zero_inherits_original_appearance(
    tmp_path: Path,
) -> None:
    source = tmp_path / "native-bylayer-style.dxf"
    output = tmp_path / "native-bylayer-style-output.dxf"
    document = ezdxf.new("R2018", setup=True)
    document.layers.add("RED_DASH", color=1, linetype="DASHED")
    dimension = document.modelspace().add_linear_dim(
        base=(0, 8),
        p1=(0, 0),
        p2=(10, 0),
        dimstyle="EZDXF",
        override={"dimlfac": 1.0},
        dxfattribs={"layer": "RED_DASH", "color": 256, "linetype": "BYLAYER"},
    )
    dimension.render()
    document.saveas(str(source))

    report = process_file(source, output)

    assert report.success, report.errors
    assert report.reconstructed_count == 1
    reopened = ezdxf.readfile(str(output))
    replacement = next(
        entity
        for entity in reopened.modelspace().query("INSERT")
        if entity.dxf.name == report.results[0].reconstructed_block
    )
    assert replacement.dxf.layer == TARGET_LAYER
    assert replacement.dxf.color == 1
    assert replacement.dxf.linetype == "DASHED"
    lines = [
        entity
        for entity in reopened.blocks.get(replacement.dxf.name)
        if entity.dxftype() == "LINE"
    ]
    assert not [
        entity
        for entity in reopened.blocks.get(replacement.dxf.name)
        if entity.dxftype() == "POINT"
    ]
    assert lines
    assert all(entity.dxf.layer == TARGET_LAYER for entity in lines)
    assert all(entity.dxf.color == 1 for entity in lines)
    assert all(entity.dxf.linetype == "DASHED" for entity in lines)


def test_exploded_reconstruction_does_not_consume_nearby_part_line(
    tmp_path: Path,
) -> None:
    source = tmp_path / "exploded-neighbor.dxf"
    output = tmp_path / "exploded-neighbor-output.dxf"
    document = ezdxf.new("R2010", setup=True)
    document.layers.add("DIMS")
    modelspace = document.modelspace()
    modelspace.add_line((0, 0), (10, 0), dxfattribs={"layer": "DIMS"})
    modelspace.add_line((0, -3), (0, 1), dxfattribs={"layer": "DIMS"})
    modelspace.add_line((10, -3), (10, 1), dxfattribs={"layer": "DIMS"})
    modelspace.add_text("10", height=2, dxfattribs={"layer": "DIMS", "insert": (3, 2)})
    neighbor = modelspace.add_line(
        (5, -2), (5, -10), dxfattribs={"layer": "DIMS"}
    )
    neighbor_handle = str(neighbor.dxf.handle)
    document.saveas(str(source))

    report = process_file(source, output)

    assert report.success, report.errors
    assert len(report.results) == 1
    assert neighbor_handle not in report.results[0].source_handles
    reopened = ezdxf.readfile(str(output))
    preserved = reopened.entitydb.get(neighbor_handle)
    assert preserved is not None and preserved.is_alive
    assert preserved.dxftype() == "LINE"
    assert preserved.dxf.layer == "DIMS"


def test_grouped_dimension_members_are_replaced_by_new_insert(tmp_path: Path) -> None:
    source = tmp_path / "grouped-dimension.dxf"
    output = tmp_path / "grouped-dimension-output.dxf"
    document = ezdxf.new("R2010", setup=True)
    document.layers.add("DIMS")
    modelspace = document.modelspace()
    members = [
        modelspace.add_line((0, 0), (10, 0), dxfattribs={"layer": "DIMS"}),
        modelspace.add_line((0, -3), (0, 1), dxfattribs={"layer": "DIMS"}),
        modelspace.add_line((10, -3), (10, 1), dxfattribs={"layer": "DIMS"}),
        modelspace.add_text(
            "10", height=2, dxfattribs={"layer": "DIMS", "insert": (3, 2)}
        ),
    ]
    document.groups.new("DIM_GROUP").set_data(members)
    document.saveas(str(source))

    report = process_file(source, output)

    assert report.success, report.errors
    assert report.reconstructed_count == 1
    reopened = ezdxf.readfile(str(output))
    group = reopened.groups.get("DIM_GROUP")
    grouped = list(group)
    assert len(grouped) == 1
    assert grouped[0].dxftype() == "INSERT"
    assert grouped[0].dxf.name == report.results[0].reconstructed_block


def test_50_item_corpus_meets_accuracy_and_false_positive_thresholds(
    accuracy_drawing: GeneratedDrawing, tmp_path: Path
) -> None:
    output = tmp_path / "accuracy-output.dxf"
    report = process_file(
        accuracy_drawing.path,
        output,
        options=ProcessingOptions(association_tolerance=0.10),
    )
    assert report.success, report.errors

    actual = _by_handle(report)
    positives = [item for item in accuracy_drawing.expected if item.is_orphan]
    negatives = [item for item in accuracy_drawing.expected if not item.is_orphan]
    assert len(accuracy_drawing.expected) >= 50
    assert negatives, "accuracy corpus needs attached negative controls"
    positive_handles = {item.handle for item in positives}

    true_positives = sum(
        1
        for item in positives
        if item.handle in actual
        and actual[item.handle].is_orphan
        and bool(actual[item.handle].reconstructed_block)
        and actual[item.handle].kind == item.kind
    )
    # orphan_only=True removes correctly attached controls.  Any result that is
    # not matched to a positive truth item is therefore a false positive,
    # including exploded detections built from interference entities.
    false_positives = sum(
        1
        for result in report.results
        if not positive_handles.intersection(result.source_handles)
    )
    direct_pass_rate = true_positives / len(positives)
    false_positive_rate = false_positives / max(
        1, true_positives + false_positives
    )

    assert direct_pass_rate >= 0.99
    assert false_positive_rate <= 0.01
