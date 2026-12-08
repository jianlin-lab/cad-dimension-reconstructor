"""识别、重构、持久化与审计的一站式处理流水线。"""

from __future__ import annotations

import os
import json
import tempfile
import time
from pathlib import Path
from typing import Any, Mapping, Optional, Union

from .audit import AuditLogger
from .detector import DimensionDetector
from .errors import CadReconstructError
from .io_adapters import open_cad_document
from .models import ProcessingOptions, ProcessingReport
from .reconstructor import DimensionReconstructor, ReconstructionSummary

PathLike = Union[str, os.PathLike]

# 流水线是交付系统的事务编排边界。检测器和重构器只修改内存文档；只有以下
# 条件全部满足时，CadDocumentSession.save 才会原子提交目标文件：
#
# - 输入、输出路径不同，且格式后缀保持一致；
# - CAD 被完整打开，识别阶段没有未处理异常；
# - 每个待处理候选均成功重构，摘要中没有补偿事务错误；
# - DXF/DWG 暂存文件写完并通过结构回读校验。
#
# 结构化报告和审计日志都不能使已完成的 CAD 事务回滚，也绝不能覆盖输入或
# 输出 CAD；但二者的交付语义不同：调用方显式给出 report_path 时，CAD 与 JSON
# 共同构成本次交付，任一缺失都令 success=False；审计日志仍是非关键运维旁路，
# 写失败只产生 warning。公共函数据此让 CLI、GUI、REST 与 Python 调用方共享
# 同一失败语义，同时允许报告失败后保留已经通过回读的完整 CAD 输出。


def _processing_options(value: Any) -> ProcessingOptions:
    # 接受 dataclass 或 Mapping，便于三种入口传参；在这里构造一次不可歧义的
    # ProcessingOptions，后续检测、重构和报告都引用同一个运行时快照。
    # 对未知/非法值保持 TypeError/ValueError，process_file 会收敛为参数错误报告。
    if value is None:
        return ProcessingOptions()
    if isinstance(value, ProcessingOptions):
        return value
    if isinstance(value, Mapping):
        return ProcessingOptions(**dict(value))
    raise TypeError("options 必须是 ProcessingOptions、dict 或 None")


def _total_entities(document: Any) -> int:
    """统计检测主布局实体；坏代理对象不会影响整次处理。"""

    # 该数字仅用于审计统计，不参与检测结果或提交判断。因此损坏代理导致计数
    # 失败时安全回退 0，而不是为了非关键指标拒绝处理整张仍可解析的图纸。
    try:
        return sum(
            1
            for entity in document.modelspace()
            if getattr(entity, "is_alive", True)
        )
    except Exception:
        return 0


def _error_text(exc: Exception) -> str:
    # 领域异常已经包含面向操作者的可行动中文提示；参数类型错误需要标明来源；
    # 其余异常保留类型名，既避免输出完整堆栈泄露路径，又方便日志快速聚类。
    if isinstance(exc, CadReconstructError):
        return str(exc)
    if isinstance(exc, (ValueError, TypeError)):
        return "处理参数无效：{}".format(exc)
    return "处理失败（{}）：{}".format(type(exc).__name__, exc)


def _audit_settings(adapter_options: Any) -> tuple:
    # 日志设置沿用 adapter_options 只是为了保持 process_file 的公共签名紧凑。
    # 同时兼容 dict 和 AdapterOptions，不要求入口层了解具体实现类型。
    if isinstance(adapter_options, Mapping):
        directory = adapter_options.get("log_directory", "logs")
        retention = adapter_options.get("retention_days", 180)
    else:
        directory = getattr(adapter_options, "log_directory", "logs")
        retention = getattr(adapter_options, "retention_days", 180)
    return directory or "logs", int(retention if retention is not None else 180)


def _prepare_audit(
    report: ProcessingReport,
    adapter_options: Any,
    report_path: Optional[PathLike] = None,
) -> Optional[AuditLogger]:
    # 先只解析并校验最终日志路径，不立即追加记录。显式 JSON 报告可能在随后
    # 写入失败并把整体 success 降为 False；延迟审计可确保每个任务仅有一条、
    # 且该条记录反映最终交付状态，同时让成功 JSON 预先包含 audit_path。
    try:
        directory, retention_days = _audit_settings(adapter_options)
        # 最终解析出的日志文件还要与全部业务产物做一次防御性比较。AuditLogger
        # 已拒绝把普通文件当日志，但显式 .jsonl 仍可能与调用方的报告路径相同；
        # 若两种写入交错，最终文件既不是合法 JSONL 也不是完整 JSON 报告。
        protected = [report.input_path, report.output_path]
        if report_path is not None:
            protected.append(report_path)
        protected_paths = []
        for value in protected:
            try:
                protected_path = Path(value).expanduser().resolve(strict=False)
            except (OSError, RuntimeError, TypeError, ValueError):
                continue
            protected_paths.append(protected_path)

        # 同时比较用户配置的日志根路径。若它等于一个尚不存在的 CAD 输出，
        # AuditLogger 会把它解释为目录并创建 ``output.dxf/日志.jsonl``；虽未直接
        # 改写 CAD，却会让后续保存因“目标是目录”失败，故必须在解析前拒绝。
        configured_path = Path(directory).expanduser().resolve(strict=False)
        if configured_path in protected_paths:
            raise ValueError("审计日志目录/文件不能与输入、输出或结构化报告路径相同")

        logger = AuditLogger(path=directory, retention_days=retention_days)
        logger_path = logger.path.expanduser().resolve(strict=False)
        for protected_path in protected_paths:
            if logger_path == protected_path:
                raise ValueError("审计日志路径不能与输入、输出或结构化报告路径相同")
        report.audit_path = str(logger.path)
        return logger
    except Exception as exc:
        # 路径准备失败发生在 JSON 序列化之前，因此 warning/audit_path=None 会被
        # 如实写进报告；审计是旁路，不改变 CAD/报告交付的 success。
        report.audit_path = None
        report.warnings.append("审计日志写入失败：{}".format(exc))
        return None


def _commit_audit(report: ProcessingReport, logger: AuditLogger) -> bool:
    """追加唯一一条最终审计记录；介质故障只降级为 warning。"""

    try:
        logger.write(report)
        return True
    except Exception as exc:
        # 审计介质不可写不应让已经原子提交的 CAD/JSON 结果变成业务失败。
        report.audit_path = None
        report.warnings.append("审计日志写入失败：{}".format(exc))
        return False


def _write_json_report(
    report: ProcessingReport,
    report_path: Optional[PathLike],
    output_path: PathLike,
) -> bool:
    # report_path=None 表示调用方不需要独立文件；ProcessingReport 仍会正常返回。
    if report_path is None:
        return True

    staging = None
    try:
        destination = Path(report_path).expanduser().resolve(strict=False)
        output = Path(output_path).expanduser().resolve(strict=False)
        source = Path(report.input_path).expanduser().resolve(strict=False)
        if destination == output or destination == source:
            # 报告是 JSON 文本，若目标等于任一 CAD 路径，写入会不可逆破坏
            # 图纸。process_file 通常会在处理前拒绝；这里保留纵深防御。
            raise ValueError("报告路径不能与输入或输出 CAD 路径相同")
        if destination.exists() and destination.is_dir():
            # 目录不能通过 os.replace 变成报告文件；显式诊断也避免创建无意义
            # 的同目录临时文件，并让 Windows/POSIX 返回一致错误语义。
            raise IsADirectoryError("报告目标是目录，必须指定 JSON 文件：{}".format(destination))

        # 与 CAD 输出相同，报告也采用同目录暂存 + fsync + os.replace。读者不会
        # 观察到半行 JSON，进程异常时已有旧报告保持完整。
        destination.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            report.to_dict(), ensure_ascii=False, indent=2, allow_nan=False
        ).encode("utf-8")
        descriptor, name = tempfile.mkstemp(
            prefix=".{}-".format(destination.name),
            suffix=".tmp",
            dir=str(destination.parent),
        )
        staging = Path(name)
        with os.fdopen(descriptor, "wb") as stream:
            # 使用二进制 UTF-8 固定跨 Windows 代码页行为；allow_nan=False 保证
            # 产物符合严格 JSON，而模型序列化层负责把非有限浮点转为 null。
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(str(staging), str(destination))
        return True
    except Exception as exc:
        # 显式报告是调用方要求的交付物：失败时不删除已经原子提交并回读成功的
        # CAD，但必须把整体结果降为失败，使 CLI 返回非零、GUI/API 不宣称双产物。
        if staging is not None:
            try:
                staging.unlink()
            except OSError:
                pass
        report.success = False
        message = "结构化 JSON 报告写入失败：{}".format(exc)
        if message not in report.errors:
            report.errors.append(message)
        return False


def _finalize_report(
    report: ProcessingReport,
    adapter_options: Any,
    report_path: Optional[PathLike],
    output_path: PathLike,
) -> None:
    """按 JSON 最终状态写一条审计记录，并同步非关键审计降级信息。"""

    logger = _prepare_audit(report, adapter_options, report_path)
    json_written = _write_json_report(report, report_path, output_path)
    if logger is None:
        # 审计路径准备 warning 已在首次 JSON 写入前产生，无需二次序列化。
        return

    # JSON 写失败会先把 success=False/error 写入内存报告；现在追加的唯一审计
    # 行因此不会误记为成功，也不会用第二条“纠正记录”污染任务计数。
    if _commit_audit(report, logger):
        return

    # 真正追加审计时的介质错误发生在 JSON 之后。若 JSON 已成功交付，原子重写
    # 一次以同步 audit_path=None 和 warning；审计仍不改变 success。首次 JSON
    # 本就失败时不做无意义重试，也避免重复错误文本。
    if json_written and report_path is not None:
        _write_json_report(report, report_path, output_path)


def process_file(
    input_path: PathLike,
    output_path: PathLike,
    options: Any = None,
    report_path: Optional[PathLike] = None,
    adapter_options: Any = None,
) -> ProcessingReport:
    """离线识别并重构一个 DXF/DWG 文件。

    任何可预期失败都会返回 ``success=False`` 的报告，而不是让 CLI/GUI 异常
    退出。底层 :func:`open_cad_document` 仍保留具体异常类型，供需要异常控制流
    的集成方使用。目标文件只会在完整成功后原子替换。
    """

    started = time.perf_counter()
    # 先保留调用方原始字符串，使得路径解析本身失败时报告仍能指出请求对象。
    requested_input = str(input_path)
    requested_output = str(output_path)

    try:
        # 参数在打开 CAD 之前验证，避免对错误配置执行昂贵的 DWG 转换。
        processing_options = _processing_options(options)
    except Exception as exc:
        # 即使参数无效也返回完整报告、写审计并按需写 JSON；这保证各入口不会因
        # 可预期用户输入直接崩溃。报告使用默认 options 便于稳定序列化。
        processing_options = ProcessingOptions()
        report = ProcessingReport(
            input_path=requested_input,
            output_path=requested_output,
            success=False,
            options=processing_options,
            errors=[_error_text(exc)],
        )
        report.elapsed_seconds = time.perf_counter() - started
        _finalize_report(report, adapter_options, report_path, output_path)
        return report

    # 报告初始值固定为失败；只有 session.save 完成原子替换后才切换 success。
    # 这种 fail-closed 写法可防止新增早退分支遗漏状态更新而误报成功。
    report = ProcessingReport(
        input_path=requested_input,
        output_path=requested_output,
        success=False,
        options=processing_options,
    )

    # 所有写目标在读取 CAD 之前完成冲突预检。report_path 是 JSON，若等于输入
    # 或输出，即使后续 _write_json_report 能跳过，也不能把 CAD 主流程标记成功；
    # 调用方必须修正交付路径，且输入与已有输出在本次调用中保持完全不触碰。
    try:
        resolved_input = Path(input_path).expanduser().resolve(strict=False)
        resolved_output = Path(output_path).expanduser().resolve(strict=False)
        resolved_report = (
            Path(report_path).expanduser().resolve(strict=False)
            if report_path is not None
            else None
        )
        if resolved_input == resolved_output:
            report.errors.append("输入与输出 CAD 路径不能相同，请另存为新文件。")
        elif resolved_report is not None and resolved_report in {
            resolved_input,
            resolved_output,
        }:
            report.errors.append("报告路径不能与输入或输出 CAD 路径相同。")
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        # 非法 PathLike 仍按结构化参数错误处理，不能绕过冲突检查后进入保存阶段。
        report.errors.append(_error_text(exc))

    if report.errors:
        report.elapsed_seconds = time.perf_counter() - started
        # 若恰是报告路径冲突，报告写函数会安全拒绝；否则尽量留下失败报告。
        _finalize_report(report, adapter_options, report_path, output_path)
        return report

    try:
        # 会话把 DWG 转换临时目录、ezdxf 文档和最终保存事务绑定在一个 with
        # 生命周期内；异常离开时所有中间文件都会清理，目标路径保持未提交状态。
        with open_cad_document(input_path, adapter_options) as session:
            document = session.document
            report.input_path = str(session.input_path)
            report.total_entities = _total_entities(document)

            # 检测阶段只读文档，先物化 results 以固定顺序，并让报告在重构前保存
            # 原始识别信息。candidate_count 包含检测器审阅过但最终过滤掉的候选。
            detector = DimensionDetector(document, processing_options)
            results = list(detector.detect())
            report.results = results
            report.detected_count = len(results)
            report.orphan_count = sum(
                1 for item in results if bool(getattr(item, "is_orphan", False))
            )
            report.candidate_count = int(
                getattr(detector, "candidate_count", len(results)) or len(results)
            )
            # fail-closed 候选（例如块定义扩展字典无法安全克隆）不进入 results，
            # 但仍以 warning、结构化跳过元数据和 skipped_count 交付审计。
            report.warnings.extend(list(getattr(detector, "warnings", []) or []))
            report.skipped_candidates.extend(
                list(getattr(detector, "skipped_candidates", []) or [])
            )
            detector_skipped = int(getattr(detector, "skipped_count", 0) or 0)

            summary = ReconstructionSummary()
            if results:
                # 重构器按候选执行补偿事务；这里不在循环中保存，确保整个文件只
                # 有一个最终提交点，也避免产生部分成功的交付 CAD。
                summary = DimensionReconstructor(
                    document, processing_options
                ).reconstruct(results)
            report.reconstructed_count = summary.reconstructed
            report.skipped_count = detector_skipped + summary.skipped

            if summary.errors:
                # 文档只存在于临时内存会话中；任一候选失败即不提交目标文件。
                # 所有候选错误一并写报告，方便修复坏图后重试，而不是只暴露首错。
                report.errors.extend(summary.errors)
            else:
                # save 内部还会执行格式一致性、非空、结构回读和原子替换；只有
                # 返回后才能把 success 设为 True，保证状态严格代表磁盘结果。
                saved_path = session.save(output_path)
                report.output_path = str(saved_path)
                report.success = True
    except Exception as exc:
        # 包含路径、读取、检测、重构和保存各阶段。领域错误保持原消息；重复错误
        # 不追加第二次，防止候选摘要与上层异常描述产生噪声。
        report.success = False
        message = _error_text(exc)
        if message not in report.errors:
            report.errors.append(message)

    report.elapsed_seconds = time.perf_counter() - started
    # 统一收尾器保证显式报告失败先确定最终 success，再只写一条审计记录；任何
    # 旁路失败都不会反向删除已经提交且完整的 CAD。
    _finalize_report(report, adapter_options, report_path, output_path)
    return report


__all__ = ["process_file"]
