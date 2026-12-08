"""Deterministic DXF generators used by black-box acceptance tests.

The fixtures deliberately use real DIMENSION entities rendered by ezdxf.  A
detached (orphan) dimension has valid definition points but no matching model
geometry at those points.  An attached dimension has the corresponding line,
circle, rays, or feature point.  This makes association tests independent from
test-only metadata.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

import ezdxf


Point2D = Tuple[float, float]

KINDS: Tuple[str, ...] = (
    "linear",
    "radius",
    "diameter",
    "angular",
    "ordinate",
)

TARGET_LAYER = "Dim_Reconstruct_Layer"
GEOMETRY_LAYER = "PART_GEOMETRY"
INTERFERENCE_LAYER = "INTERFERENCE"
ATTACHED_LAYER = "ATTACHED_DIMENSIONS"


@dataclass(frozen=True)
class ExpectedDimension:
    """Ground truth for one native dimension in a generated drawing."""

    handle: str
    kind: str
    is_orphan: bool
    value: float
    minimum_measurement_points: int
    tolerance_upper: Optional[float] = None
    tolerance_lower: Optional[float] = None


@dataclass(frozen=True)
class GeneratedDrawing:
    path: Path
    expected: Tuple[ExpectedDimension, ...]
    interference_count: int


def _new_document(version: str = "R2010"):
    # setup=True installs portable EZDXF/EZ_RADIUS/EZ_CURVED dimension styles.
    document = ezdxf.new(version, setup=True)
    document.header["$INSUNITS"] = 4  # millimetres
    document.header["$MEASUREMENT"] = 1
    for name, color, linetype in (
        (GEOMETRY_LAYER, 7, "CONTINUOUS"),
        (INTERFERENCE_LAYER, 3, "CONTINUOUS"),
        (ATTACHED_LAYER, 5, "CONTINUOUS"),
        ("ORPHAN_LINEAR", 1, "CONTINUOUS"),
        ("ORPHAN_RADIUS", 2, "CONTINUOUS"),
        ("ORPHAN_DIAMETER", 4, "CONTINUOUS"),
        ("ORPHAN_ANGULAR", 6, "CONTINUOUS"),
        ("ORPHAN_ORDINATE", 30, "CONTINUOUS"),
    ):
        document.layers.add(name=name, color=color, linetype=linetype)
    return document


def _point(origin: Point2D, length: float, angle_degrees: float) -> Point2D:
    radians = math.radians(angle_degrees)
    return (
        origin[0] + length * math.cos(radians),
        origin[1] + length * math.sin(radians),
    )


def _measurement(dimension) -> float:
    entity = dimension.dimension
    measured = entity.get_measurement()
    try:
        return float(measured)
    except (TypeError, ValueError):
        # ezdxf returns a vector for ordinate dimensions.  DXF group 70 bit 64
        # identifies X ordinate; without it the Y component is displayed.
        raw_type = int(entity.dxf.dimtype)
        component = 0 if raw_type & 64 else 1
        try:
            return float(measured[component])
        except (TypeError, IndexError):
            return float(measured.x if component == 0 else measured.y)


def _add_dimension(
    modelspace,
    kind: str,
    origin: Point2D,
    size: float,
    rotation: float,
    attached: bool,
    with_tolerance: bool = False,
) -> ExpectedDimension:
    if kind not in KINDS:
        raise ValueError("unsupported synthetic dimension kind: %s" % kind)

    dim_layer = ATTACHED_LAYER if attached else "ORPHAN_" + kind.upper()
    dim_attribs = {"layer": dim_layer}
    point_count = 2
    tolerance_upper = None
    tolerance_lower = None

    if kind == "linear":
        p1 = origin
        p2 = _point(origin, size, rotation)
        normal_angle = rotation + 90.0
        base = _point(origin, 8.0, normal_angle)
        # EZDXF's bundled demo style intentionally uses DIMLFAC=100.  Acceptance
        # fixtures model millimetres directly, so override it to 1 explicitly;
        # dedicated tests separately verify non-unit display scaling.
        override = {"dimdec": 3, "dimlfac": 1.0}
        if with_tolerance:
            override.update(
                {
                    "dimtol": 1,
                    "dimtp": 0.05,
                    "dimtm": 0.02,
                    "dimtdec": 2,
                }
            )
            tolerance_upper = 0.05
            tolerance_lower = -0.02
        dimension = modelspace.add_linear_dim(
            base=base,
            p1=p1,
            p2=p2,
            angle=rotation,
            dimstyle="EZDXF",
            override=override,
            dxfattribs=dim_attribs,
        )
        if attached:
            modelspace.add_line(p1, p2, dxfattribs={"layer": GEOMETRY_LAYER})

    elif kind == "radius":
        radius = size / 2.0
        dimension = modelspace.add_radius_dim(
            center=origin,
            radius=radius,
            angle=rotation,
            dimstyle="EZ_RADIUS",
            override={"dimlfac": 1.0, "dimdec": 3},
            dxfattribs=dim_attribs,
        )
        if attached:
            modelspace.add_circle(
                origin, radius=radius, dxfattribs={"layer": GEOMETRY_LAYER}
            )

    elif kind == "diameter":
        radius = size / 2.0
        dimension = modelspace.add_diameter_dim(
            center=origin,
            radius=radius,
            angle=rotation,
            dimstyle="EZ_RADIUS",
            override={"dimlfac": 1.0, "dimdec": 3},
            dxfattribs=dim_attribs,
        )
        if attached:
            modelspace.add_circle(
                origin, radius=radius, dxfattribs={"layer": GEOMETRY_LAYER}
            )

    elif kind == "angular":
        measured_angle = 30.0 + (int(size) % 5) * 10.0
        ray_length = max(12.0, size)
        p1 = _point(origin, ray_length, rotation)
        p2 = _point(origin, ray_length, rotation + measured_angle)
        arc_location = _point(
            origin, ray_length * 0.65, rotation + measured_angle / 2.0
        )
        dimension = modelspace.add_angular_dim_3p(
            base=arc_location,
            center=origin,
            p1=p1,
            p2=p2,
            dimstyle="EZ_CURVED",
            override={"dimaunit": 0, "dimadec": 2},
            dxfattribs=dim_attribs,
        )
        point_count = 3
        if attached:
            modelspace.add_line(origin, p1, dxfattribs={"layer": GEOMETRY_LAYER})
            modelspace.add_line(origin, p2, dxfattribs={"layer": GEOMETRY_LAYER})

    else:  # ordinate
        # Rotated ordinate dimensions are included in the 50-item corpus.  The
        # entity's own get_measurement() is the source of the expected value.
        feature = _point(origin, size, rotation)
        offset = _point((0.0, 0.0), 12.0, rotation + 90.0)
        dimension = modelspace.add_ordinate_x_dim(
            feature_location=feature,
            offset=offset,
            origin=origin,
            rotation=rotation,
            dimstyle="EZDXF",
            override={"dimdec": 3, "dimlfac": 1.0},
            dxfattribs=dim_attribs,
        )
        if attached:
            modelspace.add_point(feature, dxfattribs={"layer": GEOMETRY_LAYER})

    dimension.render()
    entity = dimension.dimension
    return ExpectedDimension(
        handle=str(entity.dxf.handle),
        kind=kind,
        is_orphan=not attached,
        value=_measurement(dimension),
        minimum_measurement_points=point_count,
        tolerance_upper=tolerance_upper,
        tolerance_lower=tolerance_lower,
    )


def _add_interference(modelspace, origin: Point2D, index: int = 0) -> int:
    """Add dimension-like items that must not become positive detections."""

    x, y = origin
    # Geometric tolerance frame: a box split into two cells, with tolerance text.
    modelspace.add_lwpolyline(
        [(x, y), (x + 18, y), (x + 18, y + 6), (x, y + 6)],
        close=True,
        dxfattribs={"layer": INTERFERENCE_LAYER},
    )
    modelspace.add_line(
        (x + 6, y), (x + 6, y + 6), dxfattribs={"layer": INTERFERENCE_LAYER}
    )
    modelspace.add_text(
        "|POSITION|0.05|A|",
        height=1.8,
        dxfattribs={"layer": INTERFERENCE_LAYER, "insert": (x + 1, y + 2)},
    )
    # Centreline and leader-like strokes, plus radius-looking ordinary text.
    modelspace.add_line(
        (x - 4, y - 8),
        (x + 22, y - 8),
        dxfattribs={"layer": INTERFERENCE_LAYER, "linetype": "CENTER"},
    )
    modelspace.add_line(
        (x + 2, y - 14),
        (x + 12, y - 10),
        dxfattribs={"layer": INTERFERENCE_LAYER},
    )
    modelspace.add_text(
        "R%d +/-0.1" % (20 + index % 7),
        height=2.0,
        rotation=(index * 13) % 180,
        dxfattribs={"layer": INTERFERENCE_LAYER, "insert": (x + 12, y - 10)},
    )
    return 6


def build_five_type_sample(path: Path) -> GeneratedDrawing:
    """Create all five orphan types, one attached control, and interference."""

    document = _new_document()
    modelspace = document.modelspace()
    expected: List[ExpectedDimension] = []
    origins: Sequence[Point2D] = (
        (100.0, 100.0),
        (220.0, 100.0),
        (330.0, 100.0),
        (440.0, 100.0),
        (550.0, 100.0),
    )
    rotations = (0.0, 31.0, 143.0, 215.0, 287.0)
    for index, kind in enumerate(KINDS):
        expected.append(
            _add_dimension(
                modelspace,
                kind,
                origins[index],
                size=40.0 + index * 3.0,
                rotation=rotations[index],
                attached=False,
                with_tolerance=kind == "linear",
            )
        )

    # The control's endpoints are backed by a real line and must remain attached.
    expected.append(
        _add_dimension(
            modelspace,
            "linear",
            (0.0, 0.0),
            size=40.0,
            rotation=0.0,
            attached=True,
        )
    )
    interference_count = _add_interference(modelspace, (20.0, 45.0))
    document.saveas(str(path))
    return GeneratedDrawing(path, tuple(expected), interference_count)


def build_accuracy_corpus(path: Path, count: int = 50) -> GeneratedDrawing:
    """Create >=50 varied annotations in one deterministic acceptance drawing."""

    if count < 50:
        raise ValueError("the acceptance corpus must contain at least 50 dimensions")
    document = _new_document()
    modelspace = document.modelspace()
    expected: List[ExpectedDimension] = []
    for index in range(count):
        column = index % 10
        row = index // 10
        origin = (100.0 + column * 95.0, 100.0 + row * 95.0)
        kind = KINDS[index % len(KINDS)]
        size = 18.0 + (index % 8) * 3.25
        rotation = float((index * 29) % 360)
        # The final five items are one attached control of every kind: for the
        # default corpus this yields 45 targets and 5 negative controls.
        attached = index >= count - len(KINDS)
        expected.append(
            _add_dimension(
                modelspace,
                kind,
                origin,
                size=size,
                rotation=rotation,
                attached=attached,
                with_tolerance=(kind == "linear" and index % 2 == 0),
            )
        )
        # Six interference entities per row keeps the total modelspace entity
        # count below 200 while covering every region of the drawing.
        if column == 0:
            _add_interference(modelspace, (20.0, origin[1]), index=index)
    document.saveas(str(path))
    return GeneratedDrawing(path, tuple(expected), 6 * ((count + 9) // 10))


def build_performance_sample(path: Path) -> GeneratedDrawing:
    """Create exactly 200 modelspace entities for the <=1 second benchmark."""

    document = _new_document()
    modelspace = document.modelspace()
    expected: List[ExpectedDimension] = []
    for index in range(20):
        origin = (50.0 + (index % 10) * 70.0, 50.0 + (index // 10) * 100.0)
        expected.append(
            _add_dimension(
                modelspace,
                KINDS[index % len(KINDS)],
                origin,
                size=20.0 + index,
                rotation=float((index * 17) % 360),
                attached=False,
                with_tolerance=index == 0,
            )
        )

    # DIMENSION entities count as 20 modelspace entities.  Add 180 harmless
    # primitives; rendered anonymous-block members do not live in modelspace.
    for index in range(180):
        x = float(index % 30) * 5.0
        y = 300.0 + float(index // 30) * 5.0
        modelspace.add_line(
            (x, y),
            (x + 1.0, y + 0.25),
            dxfattribs={"layer": INTERFERENCE_LAYER},
        )
    assert len(modelspace) == 200
    document.saveas(str(path))
    return GeneratedDrawing(path, tuple(expected), 180)


def build_version_sample(path: Path, dxf_version: str) -> GeneratedDrawing:
    """Create a small native DXF in a chosen ezdxf-supported format generation."""

    document = _new_document(dxf_version)
    modelspace = document.modelspace()
    expected = _add_dimension(
        modelspace,
        "linear",
        (100.0, 100.0),
        size=25.0,
        rotation=15.0,
        attached=False,
        with_tolerance=True,
    )
    document.saveas(str(path))
    return GeneratedDrawing(path, (expected,), 0)
