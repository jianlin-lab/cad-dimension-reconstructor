"""Common mechanical dimension-text notations."""

import pytest

from cad_reconstruct.textparse import parse_dimension_text


@pytest.mark.parametrize(
    ("text", "kind", "value"),
    (
        ("4X %%c10", "diameter", 10.0),
        ("4×⌀10", "diameter", 10.0),
        ("2-R5", "radius", 5.0),
        ("6X R3.5", "radius", 3.5),
    ),
)
def test_quantity_prefix_is_not_the_dimension_value(
    text: str, kind: str, value: float
) -> None:
    parsed = parse_dimension_text(text)

    assert parsed.is_dimension
    assert parsed.kind == kind
    assert parsed.value == pytest.approx(value)

