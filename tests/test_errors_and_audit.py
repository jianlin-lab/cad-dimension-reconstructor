"""Failure isolation, local-only processing, and 180-day audit retention."""

from __future__ import annotations

import json
import hashlib
import os
from pathlib import Path
import socket
import time

import pytest

import cad_reconstruct.pipeline as pipeline_module
from cad_reconstruct.audit import AuditLogger
from cad_reconstruct.errors import InvalidCadFileError
from cad_reconstruct.io_adapters import open_cad_document
from cad_reconstruct.models import ProcessingReport
from cad_reconstruct.pipeline import process_file
from tests.synthetic_cad import GeneratedDrawing


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.mark.parametrize(
    ("filename", "content"),
    (
        ("broken.dxf", b"this is not a dxf"),
        ("wrong-extension.txt", b"0\nSECTION\n2\nEOF\n"),
    ),
)
def test_bad_input_returns_friendly_report_without_output(
    tmp_path: Path, filename: str, content: bytes
) -> None:
    source = tmp_path / filename
    source.write_bytes(content)
    output = tmp_path / (source.stem + "-output" + source.suffix)
    report_path = tmp_path / (source.stem + "-report.json")

    report = process_file(source, output, report_path=report_path)

    assert report.success is False
    assert report.errors
    assert any(
        token in " ".join(report.errors)
        for token in ("损坏", "有效", "支持", "CAD", "DXF")
    )
    assert not output.exists()
    assert report_path.is_file()
    json.loads(report_path.read_text(encoding="utf-8"))


def test_missing_file_returns_friendly_report(tmp_path: Path) -> None:
    source = tmp_path / "missing.dxf"
    output = tmp_path / "missing-output.dxf"
    report = process_file(source, output)
    assert report.success is False
    assert report.errors
    assert not output.exists()


def test_conflicting_input_output_path_never_overwrites_source(
    five_type_drawing: GeneratedDrawing,
) -> None:
    before = _sha256(five_type_drawing.path)
    report = process_file(five_type_drawing.path, five_type_drawing.path)

    assert report.success is False
    assert report.errors
    assert _sha256(five_type_drawing.path) == before


def test_report_path_cannot_replace_input_cad(
    five_type_drawing: GeneratedDrawing, tmp_path: Path
) -> None:
    before = _sha256(five_type_drawing.path)
    output = tmp_path / "safe-output.dxf"
    report = process_file(
        five_type_drawing.path,
        output,
        report_path=five_type_drawing.path,
    )

    assert report.success is False
    assert report.errors
    assert not output.exists()
    assert _sha256(five_type_drawing.path) == before


def test_explicit_report_directory_marks_delivery_failed_but_keeps_cad(
    five_type_drawing: GeneratedDrawing, tmp_path: Path
) -> None:
    output = tmp_path / "report-directory-output.dxf"
    report_directory = tmp_path / "report.json"
    report_directory.mkdir()

    report = process_file(
        five_type_drawing.path,
        output,
        report_path=report_directory,
        adapter_options={"log_directory": tmp_path / "audit"},
    )

    assert report.success is False
    assert output.is_file()
    assert report_directory.is_dir()
    assert any("JSON 报告写入失败" in message for message in report.errors)
    audit_lines = Path(report.audit_path).read_text(encoding="utf-8").splitlines()
    assert len(audit_lines) == 1
    audit_record = json.loads(audit_lines[0])
    assert audit_record["success"] is False
    assert any("JSON 报告写入失败" in message for message in audit_record["errors"])


def test_explicit_unwritable_report_marks_delivery_failed_and_keeps_old_report(
    five_type_drawing: GeneratedDrawing, tmp_path: Path, monkeypatch
) -> None:
    output = tmp_path / "unwritable-report-output.dxf"
    report_path = tmp_path / "locked-report.json"
    report_path.write_text('{"old": true}', encoding="utf-8")
    real_replace = os.replace

    def reject_report_replace(source, destination):
        if Path(destination).resolve() == report_path.resolve():
            raise PermissionError("simulated report lock")
        return real_replace(source, destination)

    monkeypatch.setattr(pipeline_module.os, "replace", reject_report_replace)
    report = process_file(
        five_type_drawing.path,
        output,
        report_path=report_path,
        adapter_options={"log_directory": tmp_path / "audit"},
    )

    assert report.success is False
    assert output.is_file()
    assert json.loads(report_path.read_text(encoding="utf-8")) == {"old": True}
    assert any("simulated report lock" in message for message in report.errors)
    assert not list(tmp_path.glob(".locked-report.json-*.tmp"))


def test_log_directory_file_cannot_append_to_input_cad(
    five_type_drawing: GeneratedDrawing, tmp_path: Path
) -> None:
    before = _sha256(five_type_drawing.path)
    report = process_file(
        five_type_drawing.path,
        tmp_path / "safe-output.dxf",
        adapter_options={"log_directory": str(five_type_drawing.path)},
    )

    assert report.success is True
    assert report.warnings
    assert _sha256(five_type_drawing.path) == before


def test_audit_write_failure_is_warning_and_explicit_report_stays_in_sync(
    five_type_drawing: GeneratedDrawing, tmp_path: Path, monkeypatch
) -> None:
    output = tmp_path / "audit-warning-output.dxf"
    report_path = tmp_path / "audit-warning-report.json"

    def reject_audit_write(self, report):
        raise PermissionError("simulated audit lock")

    monkeypatch.setattr(pipeline_module.AuditLogger, "write", reject_audit_write)
    report = process_file(
        five_type_drawing.path,
        output,
        report_path=report_path,
        adapter_options={"log_directory": tmp_path / "audit"},
    )

    assert report.success is True
    assert output.is_file()
    assert report.audit_path is None
    assert any("simulated audit lock" in message for message in report.warnings)
    assert json.loads(report_path.read_text(encoding="utf-8")) == report.to_dict()


def test_low_level_open_preserves_specific_exception(tmp_path: Path) -> None:
    source = tmp_path / "broken.dxf"
    source.write_text("not a dxf", encoding="utf-8")
    with pytest.raises(InvalidCadFileError):
        open_cad_document(source)


def test_low_level_session_cannot_save_over_input(
    five_type_drawing: GeneratedDrawing,
) -> None:
    before = _sha256(five_type_drawing.path)
    with open_cad_document(five_type_drawing.path) as session:
        with pytest.raises(InvalidCadFileError, match="输入|原图|另存"):
            session.save(five_type_drawing.path)
    assert _sha256(five_type_drawing.path) == before


def test_missing_dwg_converter_is_a_reported_error(tmp_path: Path) -> None:
    source = tmp_path / "sample.dwg"
    # 使用有效 2007 代际签名，确保本用例抵达“转换器缺失”分支；未知签名由
    # 格式兼容测试单独验证为文件错误。
    source.write_bytes(b"AC1021" + b"test-dwg-placeholder")
    output = tmp_path / "sample-output.dwg"
    report = process_file(
        source,
        output,
        adapter_options={
            "backend": "oda",
            "oda_executable": str(tmp_path / "missing-ODAFileConverter.exe"),
        },
    )
    assert report.success is False
    assert any("转换器" in message or "ODA" in message for message in report.errors)
    assert not output.exists()


def test_processing_does_not_attempt_network_access(
    five_type_drawing: GeneratedDrawing, tmp_path: Path, monkeypatch
) -> None:
    def reject_network(*args, **kwargs):
        raise AssertionError("CAD processing attempted a network connection")

    monkeypatch.setattr(socket.socket, "connect", reject_network)
    report = process_file(
        five_type_drawing.path,
        tmp_path / "offline-output.dxf",
        report_path=tmp_path / "offline-report.json",
    )
    assert report.success, report.errors


def test_audit_log_prunes_only_records_older_than_180_days(
    tmp_path: Path,
) -> None:
    log_directory = tmp_path / "audit"
    log_directory.mkdir()
    old_log = log_directory / "cad-reconstruct-2020-01-01.jsonl"
    recent_log = log_directory / "cad-reconstruct-2099-01-01.jsonl"
    unrelated_jsonl = log_directory / "another-application.jsonl"
    unrelated = log_directory / "keep.txt"
    old_log.write_text("{}\n", encoding="utf-8")
    recent_log.write_text("{}\n", encoding="utf-8")
    unrelated_jsonl.write_text("{}\n", encoding="utf-8")
    unrelated.write_text("do not remove", encoding="utf-8")
    now = time.time()
    os.utime(old_log, (now - 181 * 86400, now - 181 * 86400))
    os.utime(recent_log, (now - 179 * 86400, now - 179 * 86400))
    os.utime(
        unrelated_jsonl,
        (now - 365 * 86400, now - 365 * 86400),
    )

    report = ProcessingReport(
        input_path="sensitive-part-name.dxf",
        output_path="output.dxf",
        success=True,
        detected_count=5,
        orphan_count=4,
        reconstructed_count=4,
        elapsed_seconds=0.25,
    )
    logger = AuditLogger(path=log_directory, retention_days=180)
    written = logger.write(report)

    assert written.is_file()
    assert not old_log.exists()
    assert recent_log.exists()
    assert unrelated_jsonl.exists()
    assert unrelated.exists()
    record = json.loads(written.read_text(encoding="utf-8").splitlines()[-1])
    assert record["file"] == "sensitive-part-name.dxf"
    assert record["statistics"]["reconstructed"] == 4
    assert "dimensions" not in record
    assert "results" not in record
