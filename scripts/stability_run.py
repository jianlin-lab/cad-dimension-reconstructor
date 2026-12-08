"""72 小时稳定性循环工具。

该脚本不会修改输入目录。每个输入只覆盖输出目录中的对应“最新结果”，并将
每轮状态追加到 JSONL，便于在 Windows 10/11 验收机上观察崩溃、失败率、
内存与句柄是否持续增长。
"""

from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
from datetime import datetime, timezone
import json
from pathlib import Path
import time
from typing import Dict, Optional, Tuple

from cad_reconstruct.config import AppConfig
from cad_reconstruct.pipeline import process_file


def _windows_process_metrics() -> Tuple[Optional[int], Optional[int]]:
    """尽力读取当前进程工作集和句柄数；非 Windows 返回空值。"""

    if not hasattr(ctypes, "windll"):
        return None, None

    class ProcessMemoryCounters(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    try:
        handle = ctypes.windll.kernel32.GetCurrentProcess()
        counters = ProcessMemoryCounters()
        counters.cb = ctypes.sizeof(counters)
        ok = ctypes.windll.psapi.GetProcessMemoryInfo(
            handle, ctypes.byref(counters), counters.cb
        )
        handle_count = wintypes.DWORD()
        got_handles = ctypes.windll.kernel32.GetProcessHandleCount(
            handle, ctypes.byref(handle_count)
        )
        memory = int(counters.WorkingSetSize) if ok else None
        handles = int(handle_count.value) if got_handles else None
        return memory, handles
    except (AttributeError, OSError):
        return None, None


def _write_record(path: Path, record: Dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n")
        stream.flush()


def main() -> int:
    parser = argparse.ArgumentParser(description="CAD 重构 72 小时稳定性循环")
    parser.add_argument("input_dir", type=Path)
    parser.add_argument("output_dir", type=Path)
    parser.add_argument("--hours", type=float, default=72.0)
    parser.add_argument("--sleep-seconds", type=float, default=0.0)
    parser.add_argument("--config", type=Path)
    args = parser.parse_args()

    source = args.input_dir.expanduser().resolve()
    output = args.output_dir.expanduser().resolve()
    if args.hours <= 0 or args.sleep_seconds < 0:
        parser.error("hours 必须大于 0，sleep-seconds 不能小于 0")
    files = sorted(
        path
        for path in source.rglob("*")
        if path.is_file() and path.suffix.lower() in (".dxf", ".dwg")
    )
    if not files:
        parser.error("输入目录没有 DXF/DWG 文件")

    config = AppConfig.load(args.config)
    options = config.make_processing_options()
    adapter = config.adapter_options()
    adapter.update(config.audit_options())
    results_path = output / "stability-results.jsonl"
    deadline = time.monotonic() + args.hours * 3600.0
    cycle = 0
    failures = 0

    while time.monotonic() < deadline:
        cycle += 1
        for input_path in files:
            relative = input_path.relative_to(source)
            output_path = output / "latest" / relative
            report_path = output_path.with_suffix(output_path.suffix + ".report.json")
            report = process_file(
                input_path,
                output_path,
                options=options,
                report_path=report_path,
                adapter_options=adapter,
            )
            memory, handles = _windows_process_metrics()
            if not report.success:
                failures += 1
            _write_record(
                results_path,
                {
                    "time": datetime.now(timezone.utc).isoformat(),
                    "cycle": cycle,
                    "file": str(relative),
                    "success": report.success,
                    "elapsed_seconds": report.elapsed_seconds,
                    "errors": report.errors,
                    "working_set_bytes": memory,
                    "handle_count": handles,
                },
            )
            if time.monotonic() >= deadline:
                break
            if args.sleep_seconds:
                time.sleep(args.sleep_seconds)

    print("完成 {} 轮，累计失败 {} 次；记录：{}".format(cycle, failures, results_path))
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())

