"""Shared pytest fixtures for public-API acceptance tests."""

from __future__ import annotations

from pathlib import Path
import sys

import pytest


# Tests also work from a source checkout without requiring an editable install.
PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from tests.synthetic_cad import (  # noqa: E402
    GeneratedDrawing,
    build_accuracy_corpus,
    build_five_type_sample,
    build_performance_sample,
)


@pytest.fixture
def five_type_drawing(tmp_path: Path) -> GeneratedDrawing:
    return build_five_type_sample(tmp_path / "five-types.dxf")


@pytest.fixture
def accuracy_drawing(tmp_path: Path) -> GeneratedDrawing:
    return build_accuracy_corpus(tmp_path / "accuracy-50.dxf", count=50)


@pytest.fixture
def performance_drawing(tmp_path: Path) -> GeneratedDrawing:
    return build_performance_sample(tmp_path / "performance-200.dxf")
