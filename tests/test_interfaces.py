"""User-facing interface contracts for CLI and the local REST service."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path

from fastapi.testclient import TestClient

from cad_reconstruct.api import app
from cad_reconstruct.cli import main as cli_main
from tests.synthetic_cad import GeneratedDrawing


def test_cli_returns_nonzero_for_structured_pipeline_failure(
    tmp_path: Path, capsys
) -> None:
    source = tmp_path / "broken.dxf"
    output = tmp_path / "broken-output.dxf"
    source.write_text("not a CAD file", encoding="utf-8")

    exit_code = cli_main(
        [
            "process",
            str(source),
            "-o",
            str(output),
            "--log-dir",
            str(tmp_path / "logs"),
        ]
    )

    assert exit_code == 2
    assert not output.exists()
    payload = json.loads(capsys.readouterr().out)
    assert payload["success"] is False
    assert payload["errors"]


def test_cli_batch_counts_reported_failures(tmp_path: Path, capsys) -> None:
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    (source_dir / "broken.dxf").write_text("bad DXF", encoding="utf-8")

    exit_code = cli_main(
        [
            "batch",
            str(source_dir),
            str(tmp_path / "output"),
            "--log-dir",
            str(tmp_path / "logs"),
        ]
    )

    assert exit_code == 3
    payload = json.loads(capsys.readouterr().out)
    assert payload["failed"] == 1
    assert payload["files"][0]["success"] is False


def test_cli_batch_rejects_output_inside_input_tree(tmp_path: Path) -> None:
    source_dir = tmp_path / "source"
    source_dir.mkdir()

    exit_code = cli_main(
        ["batch", str(source_dir), str(source_dir / "processed"), "--recursive"]
    )

    assert exit_code == 2


def test_cli_batch_rejects_missing_input_directory(tmp_path: Path) -> None:
    exit_code = cli_main(
        ["batch", str(tmp_path / "missing"), str(tmp_path / "output")]
    )

    assert exit_code == 2


def test_cli_report_printing_survives_legacy_windows_encoding(tmp_path: Path) -> None:
    environment = dict(os.environ)
    environment["PYTHONIOENCODING"] = "gbk"
    command = [
        sys.executable,
        "-c",
        "from cad_reconstruct.cli import _emit_report; _emit_report({'symbol': 'Ø'})",
    ]

    completed = subprocess.run(
        command,
        cwd=str(Path(__file__).resolve().parents[1]),
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr.decode("ascii", errors="replace")
    parsed = None
    for encoding in ("utf-8", "gbk"):
        try:
            parsed = json.loads(completed.stdout.decode(encoding))
            break
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
    assert parsed == {"symbol": "Ø"}


def test_cli_rejects_report_target_that_is_a_directory(
    five_type_drawing: GeneratedDrawing, tmp_path: Path
) -> None:
    report_directory = tmp_path / "report.json"
    report_directory.mkdir()
    output = tmp_path / "output.dxf"

    exit_code = cli_main(
        [
            "process",
            str(five_type_drawing.path),
            "-o",
            str(output),
            "--report",
            str(report_directory),
            "--overwrite",
        ]
    )

    assert exit_code == 2
    assert not output.exists()


def test_local_api_health_and_successful_delivery_zip(
    five_type_drawing: GeneratedDrawing,
) -> None:
    client = TestClient(app)
    health = client.get("/health")
    assert health.status_code == 200
    assert health.json()["offline"] is True
    documentation = client.get("/docs")
    assert documentation.status_code == 200
    assert "cdn.jsdelivr.net" not in documentation.text
    assert "unpkg.com" not in documentation.text

    with five_type_drawing.path.open("rb") as stream:
        response = client.post(
            "/v1/process",
            files={"file": (five_type_drawing.path.name, stream, "application/dxf")},
        )
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("application/zip")
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        names = archive.namelist()
        assert any(name.endswith("_reconstructed.dxf") for name in names)
        report_name = next(name for name in names if name.endswith(".report.json"))
        report = json.loads(archive.read(report_name).decode("utf-8"))
    assert report["success"] is True
    assert report["reconstructed_count"] == 5


def test_local_api_returns_422_for_pipeline_failure() -> None:
    client = TestClient(app)
    response = client.post(
        "/v1/process",
        files={"file": ("broken.dxf", b"not a CAD file", "application/dxf")},
    )

    assert response.status_code == 422
    assert response.json()["detail"]
