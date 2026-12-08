"""本地 JSONL 审计日志。

每行对应一次文件处理，不记录 CAD 实体的完整内容，便于离线交付环境中追踪
吞吐、成功率和错误原因。默认仅清理同目录中过期的
``cad-reconstruct-*.jsonl`` 本系统日志。
"""

from __future__ import annotations

import dataclasses
import json
import math
import os
import threading
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Union

PathLike = Union[str, os.PathLike]

# 审计日志是面向运行统计的最小化记录，不复制 CAD 几何、标注文本全集或文件
# 二进制内容。每行都是独立严格 JSON，因此可以用普通文本工具增量消费；一行
# 写入失败也不会使此前记录不可解析。
#
# 安全不变量：
#
# - 只有明确以 .jsonl 结尾的路径才被解释为“日志文件”；其余路径必须是目录；
# - 已存在的非 .jsonl 文件绝不能被当作日志追加，尤其不能污染 DXF/DWG；
# - 清理仅扫描 ``cad-reconstruct-*.jsonl``，不删除共享目录中的其他 JSONL；
# - 写入以 UTF-8 编码、禁止 NaN/Infinity，并在进程内互斥后执行单次 os.write；
# - 审计失败由 pipeline 降级为 warning，不改变已完成 CAD 主事务的 success。

# 锁覆盖“清理 + 打开 + 追加 + fsync”，确保本进程 GUI/API 多线程不会交错写行。
# 跨进程仍依赖操作系统 O_APPEND；单条记录保持紧凑可进一步降低交错概率。
_APPEND_LOCK = threading.Lock()


def _json_value(value: Any) -> Any:
    # JSON 标准不接受 IEEE-754 的 NaN/Infinity。递归净化保证这些值即使深藏在
    # 检测结果列表或第三方兼容对象中，也会稳定转为 null 而不是让审计写入失败。
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Path):
        # 审计记录使用普通字符串而非平台特定 Path 对象，便于跨机器集中分析。
        return str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Mapping):
        # JSON 对象键必须为字符串；转换键但保留值的递归结构。
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_value(item) for item in value]
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        # 优先尊重模型定义的稳定序列化契约，再递归净化其返回内容。
        return _json_value(to_dict())
    if dataclasses.is_dataclass(value):
        # 兼容没有显式 to_dict 的调用方 dataclass；asdict 会递归复制字段。
        return _json_value(dataclasses.asdict(value))
    # 最后退化为文本，确保日志系统不会因一个可展示的扩展类型拖垮主流程。
    return str(value)


def _attribute(value: Any, *names: str, default: Any = None) -> Any:
    # 兼容新旧报告字段名，例如 detected_count 与 detected。按顺序选择第一个
    # 存在字段，而不是用 truthiness，合法的 0/False 值不会被错误跳过。
    for name in names:
        if hasattr(value, name):
            return getattr(value, name)
    return default


def report_to_audit_record(report: Any) -> Dict[str, Any]:
    """把 ``ProcessingReport``（或兼容对象）压缩为稳定的审计结构。"""

    # 先冻结可变集合，保证同一次构造中 error_count 与 errors 内容一致；异步
    # 调用方随后追加 warning 也不会改变已经编码的这一行。
    errors = list(_attribute(report, "errors", default=[]) or [])
    warnings = list(_attribute(report, "warnings", default=[]) or [])
    detected = int(
        _attribute(report, "detected_count", "detected", default=0) or 0
    )
    reconstructed = int(
        _attribute(report, "reconstructed_count", "reconstructed", default=0) or 0
    )
    skipped = int(_attribute(report, "skipped_count", "skipped", default=0) or 0)
    elapsed = float(_attribute(report, "elapsed_seconds", default=0.0) or 0.0)
    # UTC ISO-8601 带毫秒精度，跨时区汇总时无需猜测本机时区；Z 便于日志工具识别。
    timestamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace(
        "+00:00", "Z"
    )
    return {
        # 顶层只保留定位、状态与高频统计，不把完整检测结果写入长期审计日志。
        "time": timestamp,
        "file": str(_attribute(report, "input_path", default="")),
        "output": str(_attribute(report, "output_path", default="")),
        "success": bool(_attribute(report, "success", default=not errors)),
        "elapsed_seconds": round(elapsed, 6),
        # 高频统计同时保留顶层字段，便于 grep/jq 与日志平台直接聚合。
        "detected": detected,
        "reconstructed": reconstructed,
        "skipped": skipped,
        "error_count": len(errors),
        "statistics": {
            # 嵌套 statistics 提供稳定的机器聚合分组；顶层重复字段兼顾人工检索。
            "total_entities": int(
                _attribute(report, "total_entities", default=0) or 0
            ),
            "candidates": int(
                _attribute(report, "candidate_count", default=detected) or 0
            ),
            "detected": detected,
            "orphans": int(_attribute(report, "orphan_count", default=0) or 0),
            "reconstructed": reconstructed,
            "skipped": skipped,
            "errors": len(errors),
        },
        "errors": _json_value(errors),
        "warnings": _json_value(warnings),
    }


class AuditLogger:
    """按日追加 JSONL，并按文件修改时间执行保留策略。"""

    def __init__(
        self,
        path: Optional[PathLike] = None,
        retention_days: int = 180,
        default_directory: PathLike = "logs",
    ) -> None:
        # retention_days=0 表示只保留当天/当前活动文件之外不保证历史；负数通常
        # 是配置错误，不能转换为“未来截止时间”后误删全部日志。
        if retention_days < 0:
            raise ValueError("retention_days 不能为负数")
        self.retention_days = int(retention_days)
        self.path = self._resolve_path(path, default_directory)

    @staticmethod
    def _resolve_path(
        path: Optional[PathLike], default_directory: PathLike
    ) -> Path:
        # path=None 使用默认目录；文件名按本地日期分片，便于运维按日归档，
        # 而记录内部时间仍使用 UTC 以保证跨时区排序准确。
        if path is None:
            directory = Path(default_directory)
            filename = "cad-reconstruct-{}.jsonl".format(
                datetime.now().strftime("%Y-%m-%d")
            )
            return (directory / filename).expanduser().resolve(strict=False)

        candidate = Path(path).expanduser()
        # 只有明确给出 .jsonl 才按文件处理。不能用“已存在即文件”的宽松规则：
        # 若调用者误把 input.dxf 传作 log_directory，追加 JSON 会直接破坏原图。
        if candidate.exists() and candidate.is_dir():
            filename = "cad-reconstruct-{}.jsonl".format(
                datetime.now().strftime("%Y-%m-%d")
            )
            return (candidate / filename).resolve(strict=False)
        if candidate.suffix.lower() == ".jsonl":
            return candidate.resolve(strict=False)
        if candidate.exists():
            raise ValueError(
                "审计日志路径必须是目录或 .jsonl 文件，不能使用已有普通文件：{}".format(
                    candidate
                )
            )
        # 非 .jsonl 值一律解释为目录，即使名称本身含其他扩展名。这样不存在路径
        # 不会在未来突然从“目录语义”变成“普通文件追加语义”。
        filename = "cad-reconstruct-{}.jsonl".format(
            datetime.now().strftime("%Y-%m-%d")
        )
        return (candidate / filename).resolve(strict=False)

    def prune(self, now: Optional[float] = None) -> int:
        """删除超过保留天数的同类日志；当前日志永不在本次清理中删除。"""

        directory = self.path.parent
        # 第一次运行目录尚不存在属于正常状态，write 会在追加前创建。
        if not directory.exists():
            return 0
        cutoff = (time.time() if now is None else now) - self.retention_days * 86400
        removed = 0
        # 前缀与本类自动文件名一致；共享日志目录中的 other-app.jsonl 即使过期
        # 也不属于本系统的保留策略。glob 不递归，且不会触碰 CAD/结构化报告。
        for candidate in directory.glob("cad-reconstruct-*.jsonl"):
            try:
                # 当前活动日志即使 mtime 异常也不能在已打开追加前被本轮删除。
                if candidate.resolve() == self.path.resolve():
                    continue
                if candidate.is_file() and candidate.stat().st_mtime < cutoff:
                    candidate.unlink()
                    removed += 1
            except OSError:
                # 保留策略失败不应阻断本次业务处理；下一次写入会再次尝试。
                # 常见原因是杀毒软件/日志查看器短暂占用，不代表 CAD 事务失败。
                continue
        return removed

    def write(self, report_or_record: Any) -> Path:
        # Mapping 允许测试或外部集成直接写稳定记录；报告对象则先压缩，避免把
        # 可能很大的 dimensions/results 全量复制到 180 天审计中。
        record = (
            dict(report_or_record)
            if isinstance(report_or_record, Mapping)
            else report_to_audit_record(report_or_record)
        )
        payload = (
            # 紧凑分隔符使每个任务严格占一行；ensure_ascii=False 保持中文可读，
            # 文件编码固定 UTF-8，不依赖 Windows 当前控制台代码页。
            json.dumps(
                _json_value(record),
                ensure_ascii=False,
                separators=(",", ":"),
                allow_nan=False,
            )
            + "\n"
        ).encode("utf-8")

        # 先完成整行编码才进入临界区，缩短锁持有时间并保证序列化失败不会创建空行。
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with _APPEND_LOCK:
            # 在同一锁内先清理后追加，避免两个本机工作线程同时删/写相同日志。
            self.prune()
            descriptor = os.open(
                # O_APPEND 让每次写从文件尾开始；0o600 是 POSIX 新文件的最小权限，
                # Windows 会按 ACL 处理该 mode，不影响现有企业权限策略。
                str(self.path), os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600
            )
            try:
                # 单次 os.write 减少多个本进程/工作线程之间行内容交错的概率。
                written = os.write(descriptor, payload)
                if written != len(payload):
                    raise OSError("审计日志写入不完整")
                os.fsync(descriptor)
            finally:
                # 无论短写、fsync 或其他异常都关闭描述符，避免长时间运行句柄泄漏。
                os.close(descriptor)
        return self.path


def write_audit_record(
    report: Any,
    path: Optional[PathLike] = None,
    retention_days: int = 180,
) -> Path:
    """一次性写入处理报告，返回实际 JSONL 路径。"""

    # 便捷函数仍经过相同路径安全校验、保留策略、严格 JSON 与持久化语义。
    return AuditLogger(path=path, retention_days=retention_days).write(report)


__all__ = ["AuditLogger", "report_to_audit_record", "write_audit_record"]
