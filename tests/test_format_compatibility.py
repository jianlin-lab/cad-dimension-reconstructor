"""DXF generation compatibility and opt-in real-DWG acceptance tests."""

from __future__ import annotations

import os
from pathlib import Path

import ezdxf
import pytest

import cad_reconstruct.io_adapters as adapters
from cad_reconstruct.errors import ConversionError, InvalidCadFileError
from cad_reconstruct.pipeline import process_file
from tests.synthetic_cad import build_version_sample


@pytest.mark.parametrize(
    ("generation", "acadver"),
    (
        ("R2007", "AC1021"),
        ("R2010", "AC1024"),
        ("R2013", "AC1027"),
        # AutoCAD 2018 through 2025 use the AC1032 file-format generation.
        ("R2018", "AC1032"),
    ),
)
def test_dxf_generation_is_preserved(
    tmp_path: Path, generation: str, acadver: str
) -> None:
    source = tmp_path / ("source-%s.dxf" % generation)
    output = tmp_path / ("output-%s.dxf" % generation)
    build_version_sample(source, generation)

    report = process_file(source, output)
    assert report.success, report.errors
    assert ezdxf.readfile(str(source)).dxfversion == acadver
    assert ezdxf.readfile(str(output)).dxfversion == acadver


def test_dwg_adapter_defaults_to_source_generation() -> None:
    assert adapters.AdapterOptions().output_version == "SOURCE"
    # 产品年份会规范到实际文件代际；AutoCAD 2018—2025 均使用 AC1032。
    assert adapters.AdapterOptions(output_version="ACAD2025").output_version == "ACAD2018"


@pytest.mark.parametrize(
    ("signature", "configured", "source_version", "effective_version", "dxf_generation"),
    (
        (b"AC1021", None, "ACAD2007", "ACAD2007", "R2007"),
        (b"AC1024", None, "ACAD2010", "ACAD2010", "R2010"),
        (b"AC1027", None, "ACAD2013", "ACAD2013", "R2013"),
        (b"AC1032", None, "ACAD2018", "ACAD2018", "R2018"),
        # 显式配置仍允许有意转换；2025 规范为同代际 ACAD2018/AC1032。
        (b"AC1021", "ACAD2025", "ACAD2007", "ACAD2018", "R2018"),
    ),
)
def test_dwg_session_uses_signature_generation_for_same_converter_roundtrip(
    tmp_path: Path,
    monkeypatch,
    signature: bytes,
    configured: str,
    source_version: str,
    effective_version: str,
    dxf_generation: str,
) -> None:
    source = tmp_path / "source.dwg"
    output = tmp_path / "output.dwg"
    source.write_bytes(signature + b"-simulated-dwg-body")
    intermediate = tmp_path / "converted.dxf"
    build_version_sample(intermediate, dxf_generation)
    created = []

    class FakeConverter:
        name = "fake"

        def __init__(self, output_version: str) -> None:
            self.output_version = output_version
            self.read_calls = []
            self.write_calls = []

        def dwg_to_dxf(self, dwg_source: Path, work_directory: Path) -> Path:
            self.read_calls.append((Path(dwg_source), Path(work_directory)))
            return intermediate

        def dxf_to_dwg(self, dxf_source: Path, work_directory: Path) -> Path:
            self.write_calls.append((Path(dxf_source), Path(work_directory)))
            target = Path(work_directory) / "drawing.dwg"
            target.write_bytes(
                adapters.OUTPUT_VERSION_TO_DWG_SIGNATURE[self.output_version]
                + b"-simulated-output"
            )
            return target

    def fake_select(options):
        converter = FakeConverter(options.output_version)
        created.append(converter)
        return converter

    monkeypatch.setattr(adapters, "select_dwg_converter", fake_select)
    adapter_options = {} if configured is None else {"output_version": configured}
    with adapters.CadDocumentSession(source, adapter_options) as session:
        assert session.source_dwg_version == source_version
        assert session.options.output_version == effective_version
        session.save(output)

    converter = created[0]
    assert converter.output_version == effective_version
    assert len(converter.write_calls) == 1
    # 同一实例承担输入转换、写回和最终回读验证。
    assert len(converter.read_calls) == 2
    assert output.read_bytes()[:6] == adapters.OUTPUT_VERSION_TO_DWG_SIGNATURE[
        effective_version
    ]


def test_unknown_dwg_signature_fails_before_converter_selection(
    tmp_path: Path, monkeypatch
) -> None:
    source = tmp_path / "unknown.dwg"
    source.write_bytes(b"AC9999" + b"-unsupported")

    def unexpected_select(options):
        raise AssertionError("unknown DWG signature reached converter selection")

    monkeypatch.setattr(adapters, "select_dwg_converter", unexpected_select)
    with pytest.raises(InvalidCadFileError, match="签名|不支持"):
        adapters.CadDocumentSession(source)


def test_dwg_output_with_wrong_generation_is_not_committed(
    tmp_path: Path, monkeypatch
) -> None:
    source = tmp_path / "source-2007.dwg"
    output = tmp_path / "wrong-output.dwg"
    source.write_bytes(b"AC1021-simulated-input")
    intermediate = tmp_path / "converted-2007.dxf"
    build_version_sample(intermediate, "R2007")

    class WrongGenerationConverter:
        name = "fake-wrong-generation"

        def dwg_to_dxf(self, dwg_source: Path, work_directory: Path) -> Path:
            return intermediate

        def dxf_to_dwg(self, dxf_source: Path, work_directory: Path) -> Path:
            target = Path(work_directory) / "drawing.dwg"
            # 模拟转换器忽略 ACAD2007 请求，错误地产出 AC1032。
            target.write_bytes(b"AC1032-simulated-wrong-output")
            return target

    monkeypatch.setattr(
        adapters,
        "select_dwg_converter",
        lambda options: WrongGenerationConverter(),
    )
    with adapters.CadDocumentSession(source) as session:
        with pytest.raises(ConversionError, match="版本"):
            session.save(output)
    assert not output.exists()


def test_oda_and_libredwg_commands_receive_resolved_generation(
    tmp_path: Path, monkeypatch
) -> None:
    commands = []

    def fake_run(command, timeout_seconds):
        command = tuple(str(item) for item in command)
        commands.append(command)
        if Path(command[0]).name.lower().startswith("oda"):
            output_directory = Path(command[2])
            target_type = command[4].lower()
            payload = b"AC1024-output" if target_type == "dwg" else b"DXF"
            (output_directory / ("drawing." + target_type)).write_bytes(payload)
        else:
            target = Path(command[command.index("-o") + 1])
            target.write_bytes(b"AC1027-output")

    monkeypatch.setattr(adapters, "_run_command", fake_run)
    source = tmp_path / "source.dxf"
    source.write_bytes(b"DXF-placeholder")

    oda = adapters.ODAFileConverter(Path("ODAFileConverter.exe"), "ACAD2010", 5.0)
    oda.dxf_to_dwg(source, tmp_path / "oda-work")
    assert commands[-1][3] == "ACAD2010"

    libre_work = tmp_path / "libre-work"
    libre_work.mkdir()
    libre = adapters.LibreDWGConverter(
        Path("dwg2dxf.exe"), Path("dxf2dwg.exe"), "ACAD2013", 5.0
    )
    libre.dxf_to_dwg(source, libre_work)
    assert "--as" in commands[-1]
    assert commands[-1][commands[-1].index("--as") + 1] == "r2013"


@pytest.mark.dwg
def test_real_dwg_2007_to_2025_fixture_set(tmp_path: Path) -> None:
    configured = os.environ.get("CAD_RECONSTRUCT_DWG_FIXTURES")
    if not configured:
        pytest.skip("set CAD_RECONSTRUCT_DWG_FIXTURES for licensed DWG samples")
    fixture_directory = Path(configured)
    sources = sorted(fixture_directory.glob("*.dwg"))
    assert len(sources) >= 20, "formal compatibility acceptance needs >=20 DWG files"

    for index, source in enumerate(sources):
        output = tmp_path / ("%03d-%s" % (index, source.name))
        report = process_file(
            source,
            output,
            report_path=tmp_path / ("%03d-report.json" % index),
        )
        assert report.success, "%s: %s" % (source.name, report.errors)
        assert output.is_file() and output.stat().st_size > 0
