"""命令行入口。

CLI 是最稳定的交付界面：既能供人工处理单个图纸，也可由 MES/PLM 通过
子进程调用。所有路径均在本机解析，处理过程没有任何联网逻辑。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, Optional, Sequence

from .config import AppConfig
from .errors import CadReconstructError
from .pipeline import process_file

# CLI 退出码约定：0 表示所有请求成功；2 表示单文件/参数类失败；3 表示批处理中
# 至少一张图失败。process_file 对坏图返回报告而非抛异常，因此入口必须显式读取
# report.success，不能把“Python 未崩溃”误当成 CAD 已交付成功。
#
# Windows 控制台的活动代码页可能是 GBK，而报告包含 Ø、± 等机械标注字符。
# 程序启动时优先把 stdout/stderr 固定为严格 UTF-8；若嵌入环境不允许重配置，
# JSON 输出会在写入前检测编码能力并整体退化为 ensure_ascii=True。不能使用
# backslashreplace：它会产生 JSON 标准不认识的 ``\xNN`` 转义，破坏机器可读性。


def _configure_console_streams() -> None:
    """优先把控制台/重定向流固定为严格 UTF-8。"""

    # reconfigure 自 Python 3.7 起由 TextIOWrapper 提供；pytest/caller 可能把流
    # 替换成 StringIO 或自定义代理，所以先做能力查询。UTF-8 可无损覆盖全部
    # 标注字符，strict 又保证绝不悄悄写出非法的 JSON 转义。
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if not callable(reconfigure):
            continue
        try:
            reconfigure(encoding="utf-8", errors="strict")
        except (AttributeError, OSError, ValueError):
            # 输出流可能已经关闭或不允许重配置。入口仍可继续，后续异常会按
            # 原流语义暴露；这里不能为了增强输出而阻止实际 CAD 处理。
            continue


def _common_arguments(parser: argparse.ArgumentParser) -> None:
    # 单文件与批量模式共用完全相同的算法、DWG 和审计开关，避免两条入口因
    # 参数默认值漂移产生不同识别结果。仅路径/覆盖策略由各子命令单独定义。
    parser.add_argument("--config", type=Path, help="TOML 配置文件")
    parser.add_argument("--target-layer", help="重构目标图层")
    parser.add_argument("--tolerance", type=float, dest="association_tolerance", help="挂靠判断公差")
    parser.add_argument("--cluster-radius-factor", type=float, help="散件聚类半径系数")
    parser.add_argument("--min-confidence", type=float, help="最低识别置信度 0~1")
    parser.add_argument("--all", action="store_true", help="处理所有尺寸，而非仅处理游离尺寸")
    parser.add_argument("--dwg-backend", choices=("auto", "oda", "libredwg"), help="DWG 合规转换后端")
    parser.add_argument("--oda-path", help="ODAFileConverter.exe 完整路径")
    parser.add_argument(
        "--dwg-version",
        help="DWG 输出代际；默认 source 沿用输入，可显式指定 ACAD2018",
    )
    parser.add_argument("--libredwg-dwg2dxf", help="dwg2dxf 可执行文件路径")
    parser.add_argument("--libredwg-dxf2dwg", help="dxf2dwg 可执行文件路径")
    parser.add_argument("--log-dir", type=Path, help="JSONL 审计日志目录")
    parser.add_argument("--retention-days", type=int, help="日志保留天数，默认 180")


def build_parser() -> argparse.ArgumentParser:
    # 使用 required 子命令让缺少 process/batch 的调用在业务逻辑前由 argparse
    # 拒绝；解析错误天然返回非零退出码，并打印可直接复制使用的帮助信息。
    parser = argparse.ArgumentParser(
        prog="cad-reconstruct",
        description="识别未挂靠尺寸标注并重构测量点位/标准块",
    )
    parser.add_argument("--version", action="version", version="cad-dim-reconstruct 1.0.0")
    commands = parser.add_subparsers(dest="command", required=True)

    one = commands.add_parser("process", help="处理单个 DXF/DWG 文件")
    # 默认输出永不覆盖输入；--overwrite 只允许覆盖“目标/报告已有文件”，并不
    # 放宽输入输出必须不同这一安全边界。
    one.add_argument("input", type=Path)
    one.add_argument("-o", "--output", type=Path)
    one.add_argument("--report", type=Path, help="结构化 JSON 报告路径")
    one.add_argument("--overwrite", action="store_true", help="允许覆盖已有输出")
    _common_arguments(one)

    batch = commands.add_parser("batch", help="批量处理目录中的 CAD 文件")
    # batch 保留输入目录的相对层级，recursive 仅决定枚举深度，不改变检测逻辑。
    batch.add_argument("input_dir", type=Path)
    batch.add_argument("output_dir", type=Path)
    batch.add_argument("--recursive", action="store_true")
    batch.add_argument("--overwrite", action="store_true")
    _common_arguments(batch)
    return parser


def _runtime_settings(args: argparse.Namespace) -> tuple:
    # 配置合并优先级为“内置默认 < TOML < 本次命令行”。None 表示命令行未给出，
    # 不应覆盖文件配置；--all 则显式把 orphan_only 改成 False。
    if args.log_dir is not None:
        log_directory = args.log_dir.expanduser().resolve(strict=False)
        if log_directory.exists() and log_directory.is_file():
            # --log-dir 的契约明确是目录。若接受普通文件，审计追加最坏会污染
            # 用户误选的 CAD；显式 .jsonl 文件需求可通过 Python 配置接口完成。
            raise CadReconstructError("--log-dir 必须是目录，不能是已有文件：%s" % log_directory)
    config = AppConfig.load(args.config)
    processing = config.make_processing_options(
        {
            "target_layer": args.target_layer,
            "association_tolerance": args.association_tolerance,
            "cluster_radius_factor": args.cluster_radius_factor,
            "min_confidence": args.min_confidence,
            "orphan_only": False if args.all else None,
        }
    )
    adapter = config.adapter_options(
        {
            "backend": args.dwg_backend,
            "oda_executable": args.oda_path,
            "output_version": args.dwg_version,
            "libredwg_dwg2dxf": args.libredwg_dwg2dxf,
            "libredwg_dxf2dwg": args.libredwg_dxf2dwg,
        }
    )
    audit = config.audit_options(
        {"log_directory": str(args.log_dir) if args.log_dir else None, "retention_days": args.retention_days}
    )
    # 流水线的 adapter_options 同时接收日志设置，保持公共 API 简洁。
    # 使用 key not in adapter 保留 DWG 配置中显式同名项，避免无意改变既有部署。
    adapter.update({key: value for key, value in audit.items() if key not in adapter})
    return processing, adapter


def _default_output(input_path: Path) -> Path:
    # 后缀沿用输入格式并标准化为小写；只在文件名追加标记，不修改父目录。
    return input_path.with_name("%s_reconstructed%s" % (input_path.stem, input_path.suffix.lower()))


def _ensure_writable_target(path: Path, overwrite: bool) -> None:
    # 覆盖必须由调用方显式授权。这里只创建父目录，不提前创建目标文件，避免
    # pipeline 的同目录暂存/原子替换误把空占位当成有效旧版本。
    if path.exists() and path.is_dir():
        raise CadReconstructError("目标路径是目录，必须指定文件：%s" % path)
    if path.exists() and not overwrite:
        raise CadReconstructError("输出文件已存在；请使用 --overwrite 或指定新路径：%s" % path)
    path.parent.mkdir(parents=True, exist_ok=True)


def _emit_report(report: Any) -> None:
    # 控制台输出与磁盘 .report.json 使用同一 to_dict 结构；ensure_ascii=False
    # 便于中文终端阅读；无法无损编码时整份报告改用合法 JSON ``\uXXXX`` 转义。
    # 该 helper 也可能被嵌入脚本直接导入而绕过 main，因此输出前再次幂等配置。
    _configure_console_streams()
    payload = report.to_dict() if hasattr(report, "to_dict") else report
    rendered = json.dumps(payload, ensure_ascii=False, indent=2)
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    try:
        # 先在内存中严格编码，失败时尚未向 stdout 写任何字节，重定向文件不会
        # 出现“半份 UTF-8 + 半份 ASCII JSON”的不可解析混合内容。
        rendered.encode(encoding, errors="strict")
    except (LookupError, UnicodeEncodeError):
        rendered = json.dumps(payload, ensure_ascii=True, indent=2)
    print(rendered)


def _process_one(args: argparse.Namespace) -> int:
    # 所有路径先解析为绝对路径，后续相等比较不受当前工作目录或 ``..`` 影响。
    input_path = args.input.expanduser().resolve()
    output_path = (args.output or _default_output(input_path)).expanduser().resolve()
    report_path = (args.report or output_path.with_suffix(output_path.suffix + ".report.json")).resolve()
    if output_path == input_path:
        raise CadReconstructError("输出路径不能与输入图纸相同，请另存为新文件。")
    if report_path == input_path or report_path == output_path:
        # JSON 报告绝不能覆盖源 CAD 或刚生成的目标 CAD；即便传了 --overwrite
        # 也只代表允许替换同类型旧产物，不代表允许跨类型破坏图纸。
        raise CadReconstructError("报告路径不能与输入或输出 CAD 路径相同。")
    _ensure_writable_target(output_path, args.overwrite)
    _ensure_writable_target(report_path, args.overwrite)
    options, adapter = _runtime_settings(args)
    # 流水线始终返回 ProcessingReport。报告先打印，随后按 success 决定退出码，
    # 使人工用户和自动化系统都能获得失败细节。
    report = process_file(input_path, output_path, options=options, report_path=report_path, adapter_options=adapter)
    _emit_report(report)
    # 流水线把坏图、转换器缺失等可预期错误放进结构化报告；CLI 仍需用
    # 非零退出码让批处理脚本、MES/PLM 和 CI 正确识别失败。
    return 0 if bool(getattr(report, "success", False)) else 2


def _cad_files(root: Path, recursive: bool) -> Iterable[Path]:
    # 只枚举真实文件和明确支持的扩展名，排序保证批次报告与日志顺序可重复。
    # 输出目录若位于输入目录内，已生成的 *_reconstructed 文件可能被下次运行
    # 再次枚举；部署时应使用独立目录，覆盖策略仍会阻止无意改写。
    iterator = root.rglob("*") if recursive else root.glob("*")
    return sorted(path for path in iterator if path.is_file() and path.suffix.lower() in (".dxf", ".dwg"))


def _process_batch(args: argparse.Namespace) -> int:
    # 批量处理以“单图事务”为隔离单位：一张坏图不阻断后续文件，每张图仍有
    # 自己的原子 CAD 输出、JSON 报告和审计记录。最终退出码聚合整个批次状态。
    source = args.input_dir.expanduser().resolve()
    destination = args.output_dir.expanduser().resolve()
    # 空枚举不能代表成功：输入不存在或是普通文件通常是路径拼写/部署错误，
    # 必须在创建输出目录前以非零退出码反馈。
    if not source.is_dir():
        raise CadReconstructError("批量输入路径不存在或不是目录：%s" % source)
    # 输出目录不能等于输入目录，也不能位于其子树。否则 --recursive 枚举可能在
    # 同一批次或下一次运行重新拾取 *_reconstructed 文件，造成重复重构甚至
    # --overwrite 下覆盖已有产物。路径比较在 mkdir 前执行，不留下失败空目录。
    if destination == source or source in destination.parents:
        raise CadReconstructError("批量输出目录必须位于输入目录之外。")
    destination.mkdir(parents=True, exist_ok=True)
    options, adapter = _runtime_settings(args)
    summaries = []
    failures = 0
    for input_path in _cad_files(source, args.recursive):
        # relative 保持来源层级，避免不同子目录的同名图纸覆盖；文件名追加统一
        # 后缀，输入文件始终只读。
        relative = input_path.relative_to(source)
        output_path = (destination / relative).with_name("%s_reconstructed%s" % (input_path.stem, input_path.suffix.lower()))
        report_path = output_path.with_suffix(output_path.suffix + ".report.json")
        try:
            # 每张图在执行前独立校验覆盖策略，因此已存在产物只记该图失败。
            _ensure_writable_target(output_path, args.overwrite)
            _ensure_writable_target(report_path, args.overwrite)
            report = process_file(input_path, output_path, options=options, report_path=report_path, adapter_options=adapter)
            summaries.append(report.to_dict() if hasattr(report, "to_dict") else report)
            # process_file 的可预期错误不会抛异常，必须检查 success 才能准确计数。
            if not bool(getattr(report, "success", False)):
                failures += 1
        except Exception as exc:  # 批处理不能因一张坏图中断整批任务。
            failures += 1
            summaries.append({"input_path": str(input_path), "error": str(exc)})
    print(json.dumps({"files": summaries, "failed": failures}, ensure_ascii=False, indent=2))
    # 3 与单文件的 2 区分，方便调用脚本决定重试整批还是修正单个参数。
    return 3 if failures else 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    # 必须在 argparse 可能输出帮助/错误之前配置两条标准流，否则命令行参数中
    # 的特殊字符同样可能触发本地代码页编码异常。
    _configure_console_streams()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        # 子命令分派保持显式，未来新增命令时未知值不会误落入某个默认分支。
        if args.command == "process":
            return _process_one(args)
        if args.command == "batch":
            return _process_batch(args)
        parser.error("未知命令")
    except (CadReconstructError, OSError, ValueError) as exc:
        # 可预期用户/文件错误不打印堆栈，stderr + 退出码 2 可被 MES/PLM 稳定消费。
        print("错误：%s" % exc, file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
