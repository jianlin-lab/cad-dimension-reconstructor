"""CAD 文件读写与 DWG 转换器适配。

DXF 始终由 :mod:`ezdxf` 原生读写。DWG 是封闭的二进制格式，本模块只调用
用户本机已经安装且获授权的 ODA File Converter 或 LibreDWG 命令行工具；
不会上传文件，也不会访问网络。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, fields, replace
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Sequence, Union

import ezdxf

from .errors import (
    ConversionError,
    DwgConverterUnavailableError,
    InvalidCadFileError,
)

PathLike = Union[str, os.PathLike]

# AutoCAD 2018 至 2025 共用 AC1032 文件代际；DWG 六字节签名无法进一步区分
# 产品年份，但足以选择无损写回所需的 ODA/LibreDWG 输出版本。
DWG_SIGNATURE_TO_OUTPUT_VERSION = {
    b"AC1021": "ACAD2007",
    b"AC1024": "ACAD2010",
    b"AC1027": "ACAD2013",
    b"AC1032": "ACAD2018",
}
OUTPUT_VERSION_TO_DWG_SIGNATURE = {
    version: signature
    for signature, version in DWG_SIGNATURE_TO_OUTPUT_VERSION.items()
}


def _canonical_output_version(value: Any) -> str:
    """把 source/AutoCAD 产品年份规范为转换器支持的文件代际名称。"""

    normalized = str(value or "source").strip().upper()
    if normalized == "SOURCE":
        return normalized
    if not (normalized.startswith("ACAD") and normalized[4:].isdigit()):
        raise ValueError("output_version 必须是 source 或 ACAD 加四位产品年份")
    year = int(normalized[4:])
    if 2007 <= year <= 2009:
        return "ACAD2007"
    if 2010 <= year <= 2012:
        return "ACAD2010"
    if 2013 <= year <= 2017:
        return "ACAD2013"
    if 2018 <= year <= 2025:
        return "ACAD2018"
    raise ValueError("output_version 仅支持 AutoCAD 2007—2025 文件代际")

# 设计边界与合规约束：
#
# 1. ezdxf 负责内存模型和 DXF 的原生读写，但它本身不是 DWG 编解码器。
# 2. DWG 只能经用户本机已安装、已获授权的转换器进入同一 DXF 内存流程。
# 3. 转换器以 argv 数组启动，既不经过 shell，也不会执行来自图纸的字符串。
# 4. 每次任务使用独立临时目录，避免同名图纸、并发任务及转换器残留相互污染。
# 5. 保存采用“暂存 -> 完整回读 -> fsync -> 原子替换”，目标文件不会暴露半成品。
#
# 这条边界使算法层完全不需要理解 DWG 私有二进制结构，也不会通过逆向解析绕过
# 第三方软件许可。若没有可用转换器，系统明确报错，而不是悄悄改写扩展名或降级
# 成其他格式；这是任务书中“输入输出格式一致、不可逆转换禁止”的实现基础。
#
# 外部转换器威胁/失败模型：
#
# - 程序不存在或许可证不可用：专用“转换器不可用/转换失败”异常；
# - 工具卡死：timeout 强制结束等待，正式目标保持原状；
# - 返回码非零：截取末尾诊断，不继续读取可能不存在的产物；
# - 返回码为零但无产物/空文件：适配器级非空门槛拒绝；
# - 产物非空但结构损坏：保存事务将其回转 DXF 并交给 ezdxf 完整解析；
# - 工具输出乱码/超长日志：替换不可解码字节，并限制进入报告的诊断长度。
#
# 任一失败都只发生在会话临时目录或最终目录的随机暂存名上；只有通过回读的
# 文件才由 os.replace 切换为正式输出。输入文件在整个生命周期中只读。


@dataclass(frozen=True)
class AdapterOptions:
    """DWG 适配器配置。

    ``backend`` 可取 ``auto``、``oda`` 或 ``libredwg``。路径留空时只在
    ``PATH``、显式环境变量及 Windows 的常见安装目录中查找，不会下载安装。
    ``output_version=source`` 会从输入 DWG 签名解析并沿用原文件代际；显式
    ``ACADxxxx`` 表示操作者有意转换到指定代际。
    """

    backend: str = "auto"
    oda_executable: Optional[str] = None
    output_version: str = "source"
    libredwg_dwg2dxf: Optional[str] = None
    libredwg_dxf2dwg: Optional[str] = None
    timeout_seconds: float = 120.0
    # 由 pipeline 消费；放在同一对象中是为了兼容 CLI 的单一 adapter_options。
    log_directory: str = "logs"
    retention_days: int = 180

    def __post_init__(self) -> None:
        # frozen dataclass 可作为不可变运行时快照传递；规范化必须通过
        # object.__setattr__ 完成，防止不同入口对大小写和数字类型理解不一致。
        # 在启动外部程序之前拒绝无意义的超时/保留周期，可把配置错误与转换错误
        # 清楚地区分开，最终用户也能获得可操作的中文诊断。
        backend = str(self.backend or "auto").strip().lower()
        output_version = _canonical_output_version(self.output_version)
        timeout_seconds = float(self.timeout_seconds)
        retention_days = int(self.retention_days)
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds 必须大于 0")
        if retention_days < 0:
            raise ValueError("retention_days 不能为负数")
        object.__setattr__(self, "backend", backend)
        object.__setattr__(self, "output_version", output_version)
        object.__setattr__(self, "timeout_seconds", timeout_seconds)
        object.__setattr__(self, "retention_days", retention_days)

    @classmethod
    def from_value(cls, value: Any = None) -> "AdapterOptions":
        # 公共 API 同时服务 CLI、GUI 和 Python 调用方，因此接受三种轻量输入。
        # Mapping 仍执行严格字段白名单；未知项通常意味着拼写错误，若直接忽略
        # 可能导致用户误以为已选择某个获授权后端，实际却走了 auto 回退。
        if value is None:
            return cls()
        if isinstance(value, cls):
            return value
        if isinstance(value, str):
            return cls(backend=value)
        if isinstance(value, Mapping):
            valid = {item.name for item in fields(cls)}
            unknown = sorted(set(value) - valid)
            if unknown:
                raise ValueError("未知的 DWG 适配器配置项：" + ", ".join(unknown))
            return cls(**dict(value))
        raise TypeError("adapter_options 必须是 dict、后端名称或 AdapterOptions")


def _read_dwg_source_version(path: Path) -> str:
    """读取并校验 DWG 六字节版本签名，返回转换器使用的 ACAD 代际。"""

    try:
        with path.open("rb") as stream:
            signature = stream.read(6)
    except OSError as exc:
        raise InvalidCadFileError("无法读取 DWG 文件头：{}".format(exc)) from exc
    version = DWG_SIGNATURE_TO_OUTPUT_VERSION.get(signature)
    if version is None:
        readable = signature.decode("ascii", errors="backslashreplace")
        raise InvalidCadFileError(
            "未知或不支持的 DWG 版本签名 {!r}；仅支持 AutoCAD 2007—2025 "
            "的 AC1021/AC1024/AC1027/AC1032 代际。".format(readable)
        )
    return version


def _limited_detail(stdout: str, stderr: str) -> str:
    """截取转换器诊断，既保留排障信息又避免日志无限增长。"""

    # stderr 优先，因为 ODA/LibreDWG 通常把失败原因写在那里。NUL 会破坏部分
    # JSON/终端消费者；只保留尾部是因为命令行工具往往在最后输出根因和退出摘要。
    detail = (stderr or stdout or "未返回诊断信息").strip().replace("\x00", "")
    return detail[-1200:]


def _run_command(command: Sequence[str], timeout_seconds: float) -> None:
    # 安全约束：此处故意不使用 shell=True。路径、版本和通配模式分别作为 argv
    # 传入，因此文件名中的空格、&、| 等字符不会被命令解释器二次执行。
    # stdout/stderr 必须被消费，否则某些转换器大量输出时可能填满管道并死锁；
    # errors="replace" 又能容忍厂商工具按本地代码页输出的不可解码字节。
    kwargs: Dict[str, Any] = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "errors": "replace",
        "timeout": timeout_seconds,
        "check": False,
    }
    if os.name == "nt":
        # 桌面版不应在每张图纸转换时闪出控制台窗口；该标志只影响呈现，
        # 不改变子进程权限，也不会隐藏返回码或诊断流。
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        # subprocess.run 同步等待是有意设计：一张图纸的转换必须在检测开始前
        # 完整结束，避免后台转换进程与会话临时目录清理竞态。
        completed = subprocess.run(list(command), **kwargs)
    except FileNotFoundError as exc:
        raise DwgConverterUnavailableError(
            "DWG 转换器不可执行，请检查配置的程序路径。"
        ) from exc
    except subprocess.TimeoutExpired as exc:
        # TimeoutExpired 由 subprocess 负责终止/回收子进程后抛出；上层不会把
        # 超时目录中的任何残缺文件作为输入继续处理。
        raise ConversionError(
            "DWG 转换超时（{:.0f} 秒），请检查图纸或转换器安装。".format(
                timeout_seconds
            )
        ) from exc
    except OSError as exc:
        raise ConversionError("无法启动 DWG 转换器：{}".format(exc)) from exc

    if completed.returncode != 0:
        # 仅以零返回码作为“命令完成”的第一道门；随后各适配器还会检查产物，
        # 会话保存阶段则进一步执行结构回读，形成三层完整性校验。
        raise ConversionError(
            "DWG 转换器执行失败（退出码 {}）：{}".format(
                completed.returncode,
                _limited_detail(completed.stdout, completed.stderr),
            )
        )


def _resolve_program(configured: Optional[str], candidates: Sequence[str]) -> Optional[Path]:
    # 显式配置优先：它可能是完整路径，也可能是 PATH 中的程序名。
    # 没有配置时只做 shutil.which 查找，不下载、不注册组件、不修改系统 PATH。
    # resolve() 把后续日志和命令行都固定到绝对路径，便于审计实际使用的程序。
    if configured:
        configured_path = Path(configured).expanduser()
        if configured_path.is_file():
            return configured_path.resolve()
        found = shutil.which(configured)
        return Path(found).resolve() if found else None
    for name in candidates:
        found = shutil.which(name)
        if found:
            return Path(found).resolve()
    return None


def _find_oda(configured: Optional[str]) -> Optional[Path]:
    # 查找顺序是“参数/环境变量/PATH -> Windows 常见安装目录”。显式值拥有最高
    # 优先级，部署方可固定经过验收的版本，而 auto 模式仍适合普通桌面安装。
    direct = _resolve_program(
        configured or os.environ.get("ODA_FILE_CONVERTER"),
        ("ODAFileConverter", "ODAFileConverter.exe"),
    )
    if direct:
        return direct

    if os.name == "nt":
        # ODA 的安装目录会带版本号，因此只在两个 Program Files 根下做浅层搜索。
        # 不递归扫描整块磁盘：既控制启动耗时，也避免误选用户目录中的同名程序。
        # reverse 排序让并存的版本倾向较新的目录名；严格版本部署仍应显式配置。
        patterns = (
            "ODA/ODAFileConverter*/ODAFileConverter.exe",
            "Open Design Alliance/ODAFileConverter*/ODAFileConverter.exe",
            "ODAFileConverter*/ODAFileConverter.exe",
        )
        for env_name in ("ProgramFiles", "ProgramFiles(x86)"):
            root = os.environ.get(env_name)
            if not root:
                continue
            for pattern in patterns:
                matches = sorted(Path(root).glob(pattern), reverse=True)
                if matches:
                    return matches[0].resolve()
    return None


class DwgConverter:
    """DWG/DXF 双向转换器的最小接口。"""

    # 算法层只依赖这两个方向，因而不会耦合厂商命令行细节。要求双向能力是
    # 为了保证 DWG 输入最终仍输出 DWG，而不是留下中间 DXF 造成格式漂移。
    name = "unknown"

    def dwg_to_dxf(self, source: Path, work_directory: Path) -> Path:
        raise NotImplementedError

    def dxf_to_dwg(self, source: Path, work_directory: Path) -> Path:
        raise NotImplementedError


class ODAFileConverter(DwgConverter):
    """Open Design Alliance File Converter 命令行适配器。"""

    # ODA File Converter 是外部可执行程序，本项目既不捆绑许可证，也不尝试
    # 控制其安装。交付环境必须自行确认版本授权与目标 AutoCAD 文件版本支持。
    name = "oda"

    def __init__(
        self, executable: Path, output_version: str, timeout_seconds: float
    ) -> None:
        self.executable = executable
        self.output_version = output_version
        self.timeout_seconds = timeout_seconds

    def _convert(self, source: Path, target_type: str, work_directory: Path) -> Path:
        # ODA CLI 以输入/输出“目录”而非单文件为核心参数。把一张图复制到隔离
        # 目录并改成稳定文件名，可避免输入目录中的其他 CAD 被意外批量转换。
        # 所有中间产物都在会话临时目录内，退出上下文后由系统统一清理。
        input_directory = work_directory / "oda_input"
        output_directory = work_directory / "oda_output"
        input_directory.mkdir(parents=True, exist_ok=True)
        output_directory.mkdir(parents=True, exist_ok=True)

        source_suffix = source.suffix.lower()
        local_source = input_directory / ("drawing" + source_suffix)
        shutil.copyfile(str(source), str(local_source))
        # 参数顺序遵循 ODA 的目录批处理接口：输入目录、输出目录、版本、格式、
        # 递归标志、Audit 标志、输入过滤器。Audit=1 是输出可信度的第一道保障。
        command = (
            str(self.executable),
            str(input_directory),
            str(output_directory),
            self.output_version,
            target_type.upper(),
            "0",  # 不递归；隔离目录内只有一个输入文件。
            "1",  # 启用 ODA audit，拒绝悄悄输出损坏文件。
            "*.{}".format(source_suffix.lstrip(".").upper()),
        )
        _run_command(command, self.timeout_seconds)

        # 不假设厂商对文件名大小写的处理；只按目标扩展名筛选，再选最新产物。
        # 非空校验可以拦截“返回码为零但许可证弹窗/坏图导致没有输出”的情况。
        suffix = "." + target_type.lower()
        candidates = sorted(
            (item for item in output_directory.iterdir() if item.suffix.lower() == suffix),
            key=lambda item: item.stat().st_mtime,
            reverse=True,
        )
        if not candidates or not candidates[0].is_file() or candidates[0].stat().st_size == 0:
            raise ConversionError(
                "ODA File Converter 未生成有效的 {} 文件。".format(target_type.upper())
            )
        return candidates[0]

    def dwg_to_dxf(self, source: Path, work_directory: Path) -> Path:
        # 输入方向只返回临时 DXF 路径，不改写 source；其生命周期属于会话。
        return self._convert(source, "dxf", work_directory)

    def dxf_to_dwg(self, source: Path, work_directory: Path) -> Path:
        # 输出方向仍先写转换目录，CadDocumentSession 再复制到最终目录的随机暂存名。
        return self._convert(source, "dwg", work_directory)


class LibreDWGConverter(DwgConverter):
    """GNU LibreDWG 的 ``dwg2dxf`` / ``dxf2dwg`` CLI 适配器。"""

    # LibreDWG 是可选的本地开源后端。现代 DWG 的覆盖程度应由部署方使用真实
    # 样本验收；适配层不会声称其能力等同 ODA，也不会掩盖转换或回读失败。
    name = "libredwg"

    def __init__(
        self,
        dwg2dxf: Path,
        dxf2dwg: Path,
        output_version: str,
        timeout_seconds: float,
    ) -> None:
        self.dwg2dxf = dwg2dxf
        self.dxf2dwg = dxf2dwg
        self.output_version = output_version
        self.timeout_seconds = timeout_seconds

    @staticmethod
    def _validate_output(target: Path, label: str) -> Path:
        # 这里只验证“程序确实产出非空文件”；语法/结构完整性由 CadDocumentSession
        # 保存事务中的回读负责，避免两个适配器各自实现不同的验收尺度。
        if not target.is_file() or target.stat().st_size == 0:
            raise ConversionError("LibreDWG 未生成有效的 {} 文件。".format(label))
        return target

    def dwg_to_dxf(self, source: Path, work_directory: Path) -> Path:
        target = work_directory / "drawing.dxf"
        # LibreDWG 使用 GNU 风格参数；所有路径均作为独立 argv 传入，避免 shell 注入。
        # 固定输出到隔离目录还可阻止工具依据输入名覆盖用户原文件。
        _run_command(
            (str(self.dwg2dxf), "-o", str(target), str(source)),
            self.timeout_seconds,
        )
        return self._validate_output(target, "DXF")

    def dxf_to_dwg(self, source: Path, work_directory: Path) -> Path:
        target = work_directory / "drawing.dwg"
        # 命令以列表逐项构造，版本参数仅做格式规范化，不拼接为 shell 字符串。
        command = [str(self.dxf2dwg), "-o", str(target)]
        # LibreDWG 的版本参数是 --as rNNNN（-v 表示日志详细度）。
        if self.output_version:
            version = self.output_version.strip().lower()
            if version.startswith("acad"):
                version = "r" + version[4:]
            elif not version.startswith("r"):
                version = "r" + version
            command.extend(("--as", version))
        command.append(str(source))
        _run_command(command, self.timeout_seconds)
        return self._validate_output(target, "DWG")


def select_dwg_converter(options: Any = None) -> DwgConverter:
    """按配置选择一个可双向工作的本地 DWG 转换器。"""

    # auto 的确定性优先级为 ODA -> LibreDWG。只有当对应的双向工具都存在时才
    # 返回后端，防止出现“DWG 能读、处理后却无法按原格式写回”的半能力状态。
    # 显式选择某后端时不再静默回退，部署错误会以专用异常暴露给操作者。
    config = AdapterOptions.from_value(options)
    # source 只有结合一张已校验输入 DWG 才能解析。CadDocumentSession 会先替换
    # 为具体 ACAD 代际；拒绝公共函数直接把字符串 SOURCE 传给外部转换器。
    if config.output_version == "SOURCE":
        raise DwgConverterUnavailableError(
            "output_version=source 必须通过 open_cad_document 从输入 DWG 解析。"
        )
    backend = config.backend.strip().lower()
    if backend not in {"auto", "oda", "libredwg"}:
        raise DwgConverterUnavailableError(
            "未知 DWG 后端 {!r}；可选 auto、oda、libredwg。".format(config.backend)
        )

    if backend in {"auto", "oda"}:
        # ODA 对多个 AutoCAD 版本的生产兼容性通常更适合作为默认首选；许可证
        # 由本地安装承担，本代码只验证可执行文件存在并调用公开 CLI。
        oda = _find_oda(config.oda_executable)
        if oda:
            return ODAFileConverter(
                oda, config.output_version, config.timeout_seconds
            )
        if backend == "oda":
            raise DwgConverterUnavailableError(
                "未找到 ODA File Converter。请安装获授权版本，并设置 "
                "adapter_options['oda_executable'] 或环境变量 ODA_FILE_CONVERTER。"
            )

    if backend in {"auto", "libredwg"}:
        # 双向二进制必须成对出现。只找到 dwg2dxf 时仍拒绝接单，否则输出格式
        # 一致性会在流程末端才失败，浪费识别和重构时间。
        dwg2dxf = _resolve_program(
            config.libredwg_dwg2dxf or os.environ.get("LIBREDWG_DWG2DXF"),
            ("dwg2dxf", "dwg2dxf.exe"),
        )
        dxf2dwg = _resolve_program(
            config.libredwg_dxf2dwg or os.environ.get("LIBREDWG_DXF2DWG"),
            ("dxf2dwg", "dxf2dwg.exe"),
        )
        if dwg2dxf and dxf2dwg:
            return LibreDWGConverter(
                dwg2dxf,
                dxf2dwg,
                config.output_version,
                config.timeout_seconds,
            )
        if backend == "libredwg":
            raise DwgConverterUnavailableError(
                "LibreDWG 不完整：需要同时配置 dwg2dxf 与 dxf2dwg 可执行程序。"
            )

    raise DwgConverterUnavailableError(
        # auto 到这里表示两条合法路径都不可用；不尝试把 DXF 内容伪装成 .dwg，
        # 也不调用任何在线转换服务，符合本地离线与格式一致性要求。
        "未找到可用的 DWG 转换器。请安装获授权的 ODA File Converter，或安装 "
        "LibreDWG 的 dwg2dxf/dxf2dwg；也可在 adapter_options 中填写完整路径。"
    )


def _read_dxf(path: Path):
    # 所有 DXF——包括原始输入、DWG 的中间结果和保存后的回读文件——都经过
    # 这一入口，从而获得一致的中文错误语义。这里只收敛可预期的 I/O/格式错误，
    # 其余编程错误仍向上冒泡，便于开发阶段定位缺陷。
    try:
        return ezdxf.readfile(str(path))
    except (OSError, IOError) as exc:
        raise InvalidCadFileError("无法读取 CAD 文件：{}".format(exc)) from exc
    except (ezdxf.DXFError, ValueError, UnicodeError) as exc:
        raise InvalidCadFileError(
            "CAD 文件不是有效的 DXF，或文件结构已经损坏：{}".format(exc)
        ) from exc


class CadDocumentSession:
    """一个隔离、自动清理的 CAD 处理会话。

    通过 :func:`open_cad_document` 创建，并作为上下文管理器使用。``save`` 会先
    在目标目录生成临时文件，全部成功后再用 ``os.replace`` 原子提交。
    """

    def __init__(self, input_path: PathLike, adapter_options: Any = None) -> None:
        # strict=True 先固定并验证真实输入路径。后续即使调用方更改工作目录，
        # 会话仍指向同一文件；同时拒绝目录和非 CAD 扩展名，减少工具误用范围。
        try:
            self.input_path = Path(input_path).expanduser().resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise InvalidCadFileError("输入文件不存在或无法访问：{}".format(input_path)) from exc
        if not self.input_path.is_file():
            raise InvalidCadFileError("输入路径不是文件：{}".format(self.input_path))

        self.extension = self.input_path.suffix.lower()
        if self.extension not in {".dxf", ".dwg"}:
            raise InvalidCadFileError("仅支持 .dxf 与 .dwg 文件。")

        self.options = AdapterOptions.from_value(adapter_options)
        # TemporaryDirectory 是这次处理的隔离边界。转换、验证与失败残留均不进入
        # 用户目标目录；close() 可在正常退出和异常退出两条路径上统一回收。
        self._temporary = tempfile.TemporaryDirectory(prefix="cad-reconstruct-")
        self.work_directory = Path(self._temporary.name)
        self.converter: Optional[DwgConverter] = None
        self.source_dxf = self.input_path
        self.document = None
        self.dxfversion = ""
        self.source_dwg_version = ""

        try:
            if self.extension == ".dwg":
                # 无论最终沿用还是显式转换，都先验证源 DWG 六字节签名；未知版本
                # 不得交给转换器猜测并静默产出另一代际文件。
                self.source_dwg_version = _read_dwg_source_version(self.input_path)
                effective_version = (
                    self.source_dwg_version
                    if self.options.output_version == "SOURCE"
                    else self.options.output_version
                )
                # 同一个含具体代际的不可变配置用于读入和写回，保证默认 source
                # 模式不会在处理后退化为固定 ACAD2018。
                self.options = replace(
                    self.options, output_version=effective_version
                )
                # DWG 只在边界处转换为临时 DXF；识别/重构始终针对同一种 ezdxf
                # 文档模型，避免两套几何算法产生坐标或实体语义差异。
                self.converter = select_dwg_converter(self.options)
                convert_dir = self.work_directory / "dwg-to-dxf"
                convert_dir.mkdir()
                self.source_dxf = self.converter.dwg_to_dxf(
                    self.input_path, convert_dir
                )
            self.document = _read_dxf(self.source_dxf)
            # 记录读入版本用于写回校验，防止调用方或库默认值无意升级/降级格式。
            self.dxfversion = self.document.dxfversion
        except Exception:
            # __init__ 失败时上下文管理器尚未接管，因此必须在这里主动清理。
            self.close()
            raise

    def __enter__(self) -> "CadDocumentSession":
        # document 已在构造阶段完整解析；进入 with 即可安全供检测器只读/重构器
        # 内存修改，仍未触碰正式输出路径。
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        # 无论调用块正常返回还是抛异常都清理转换中间件；不在此抑制原异常。
        self.close()

    def close(self) -> None:
        # close 设计为幂等：__exit__、构造失败和调用方显式关闭可以安全叠加。
        temporary = getattr(self, "_temporary", None)
        if temporary is not None:
            temporary.cleanup()
            self._temporary = None

    @staticmethod
    def _staging_path(output_path: Path) -> Path:
        # 暂存文件必须与最终文件位于同一目录，os.replace 才能在同一文件系统内
        # 提供原子重命名语义；放到系统临时盘可能跨卷并退化为复制。
        # mkstemp 原子占名，避免并发任务选到同一路径，随后关闭句柄交给 CAD 库。
        output_path.parent.mkdir(parents=True, exist_ok=True)
        handle, name = tempfile.mkstemp(
            prefix=".{}-".format(output_path.stem),
            suffix=output_path.suffix,
            dir=str(output_path.parent),
        )
        os.close(handle)
        staging = Path(name)
        # 部分 CAD 工具拒绝覆盖 mkstemp 创建的空文件。
        staging.unlink()
        return staging

    @staticmethod
    def _durable_replace(staging: Path, output_path: Path) -> None:
        # Windows 的 FlushFileBuffers 要求可写句柄；``rb`` 会报 Bad file descriptor。
        # fsync 先把暂存内容推向持久介质，再由 os.replace 一次切换目录项。即使
        # 目标原先存在，读者看到的也应是旧完整文件或新完整文件，而非写入中状态。
        with staging.open("r+b") as stream:
            os.fsync(stream.fileno())
        os.replace(str(staging), str(output_path))

    def save(self, output_path: PathLike) -> Path:
        # 保存事务的失败语义：在回读通过和 durable replace 之前，目标路径不变；
        # 任一步骤抛错只删除本次暂存文件，输入文件与已有目标均不会被破坏。
        if self.document is None:
            raise InvalidCadFileError("CAD 会话已经关闭或尚未成功打开。")
        output = Path(output_path).expanduser().resolve(strict=False)
        # CadDocumentSession 是公开低层接口，不能只依赖 process_file 的前置检查。
        # 直接调用 session.save(input_path) 也必须在创建暂存文件前拒绝原地覆盖。
        if output == self.input_path:
            raise InvalidCadFileError("输出路径不能与输入 CAD 相同，请另存为新文件。")
        # 扩展名相等只是第一道格式约束：DXF 还校验 dxfversion，DWG 则用同一
        # 转换器回读。这里不依据文件名推测/改变实际内容格式。
        if output.suffix.lower() != self.extension:
            raise InvalidCadFileError(
                "输出文件必须保持输入格式 {}，当前为 {}。".format(
                    self.extension, output.suffix or "无扩展名"
                )
            )
        if output.exists() and output.is_dir():
            raise InvalidCadFileError("输出路径是目录，不能写入 CAD 文件。")

        # ezdxf 默认保留读入文档的版本；这里显式恢复，防止调用方误改。
        # 这也是 DXF/DWG 版本与实体兼容性验收的前置条件。
        if self.dxfversion:
            self.document.dxfversion = self.dxfversion

        # 保存结果矩阵：
        #
        # - 写暂存失败：删除暂存，原目标不变；
        # - DXF 回读/版本失败：删除暂存，原目标不变；
        # - DWG 回转或 DXF 解析失败：删除暂存，原目标不变；
        # - fsync/replace 失败：尽力删除暂存，原目标按操作系统原子语义保持；
        # - 全部成功：正式路径一次切换，新文件已经过结构验证。
        staging = self._staging_path(output)
        try:
            if self.extension == ".dxf":
                # DXF 可直接写到最终目录的暂存名，但仍需后续完整解析才可提交。
                self.document.saveas(str(staging))
            else:
                # DWG 写回链路为“内存文档 -> 临时 DXF -> 合规转换器 -> 暂存 DWG”。
                # 处理后的 DXF 不对外暴露，用户得到的扩展名和格式与输入一致。
                processed = self.work_directory / "processed.dxf"
                self.document.saveas(str(processed))
                convert_dir = self.work_directory / "dxf-to-dwg"
                convert_dir.mkdir()
                assert self.converter is not None
                converted = self.converter.dxf_to_dwg(processed, convert_dir)
                # copyfile 只复制字节，不继承转换器临时文件的权限/时间元数据；
                # 正式输出的目录策略由用户目标目录控制。
                shutil.copyfile(str(converted), str(staging))

            if not staging.is_file() or staging.stat().st_size == 0:
                # 非空是成本最低的通用门槛；真正的结构验证紧随其后。
                raise ConversionError("处理完成但没有生成有效的输出文件。")

            if self.extension == ".dxf":
                # 原子提交前重新走一次完整 DXF 解析，防止磁盘写入截断或编码异常。
                # 版本也必须与会话读入值一致，以免“可解析但格式被降级”漏过验收。
                verified = _read_dxf(staging)
                if verified.dxfversion != self.dxfversion:
                    raise ConversionError(
                        "DXF 输出版本校验失败：期望 {}，实际 {}。".format(
                            self.dxfversion, verified.dxfversion
                        )
                    )
            else:
                # DWG 无法靠文件头充分证明结构完整，因此用同一合规转换器回读
                # 为临时 DXF，再由 ezdxf 完整解析；验证产物仍位于隔离目录。
                # 回读失败时绝不提交暂存 DWG，避免把只有文件头的损坏产物交付。
                try:
                    actual_version = _read_dwg_source_version(staging)
                except InvalidCadFileError as exc:
                    raise ConversionError(
                        "DWG 输出版本签名校验失败：{}".format(exc)
                    ) from exc
                if actual_version != self.options.output_version:
                    raise ConversionError(
                        "DWG 输出版本校验失败：期望 {}，实际 {}。".format(
                            self.options.output_version, actual_version
                        )
                    )
                verify_dir = self.work_directory / "verify-dwg"
                verify_dir.mkdir()
                assert self.converter is not None
                verification_dxf = self.converter.dwg_to_dxf(staging, verify_dir)
                _read_dxf(verification_dxf)
            self._durable_replace(staging, output)
            # 返回 resolve 后的正式路径，报告、CLI 与 API 不会误展示暂存文件名。
            return output
        except Exception:
            # 清理失败不得覆盖原始根因；暂存名带随机后缀，即便极端情况下无法
            # 删除，也不会被后续任务当成正式 CAD 输出读取。
            try:
                if staging.exists():
                    staging.unlink()
            except OSError:
                pass
            raise


def open_cad_document(
    input_path: PathLike, adapter_options: Any = None
) -> CadDocumentSession:
    """打开 DXF/DWG 并返回需在 ``with`` 中使用的隔离会话。"""

    # 返回会话而非裸 document，是为了强制把转换器、中间目录和保存事务绑定在
    # 同一生命周期内。推荐调用方式为 ``with open_cad_document(...) as session``。
    return CadDocumentSession(input_path, adapter_options)


__all__ = [
    "AdapterOptions",
    "CadDocumentSession",
    "DwgConverter",
    "ODAFileConverter",
    "LibreDWGConverter",
    "open_cad_document",
    "select_dwg_converter",
]
