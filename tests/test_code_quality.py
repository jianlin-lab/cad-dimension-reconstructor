"""Task-book code quality gates."""

from pathlib import Path

from scripts.check_comment_ratio import measure


def test_core_source_comment_ratio_is_at_least_25_percent() -> None:
    root = Path(__file__).resolve().parents[1] / "src" / "cad_reconstruct"
    comments, total, ratio = measure(sorted(root.glob("*.py")))
    assert total > 0
    assert ratio >= 0.25, "comment ratio %.2f%% (%d/%d)" % (
        ratio * 100.0,
        comments,
        total,
    )

