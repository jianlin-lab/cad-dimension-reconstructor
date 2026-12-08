"""核心数据模型。

本模块故意不导入 :mod:`ezdxf`，这样配置读取、JSON 审计和 API 层即使在
CAD 运行时尚未安装时也可以正常导入。所有坐标均约定为 WCS（世界坐标系）。
"""

from dataclasses import asdict, dataclass, field, is_dataclass
import math
from typing import Any, Dict, List, Optional, Tuple


Point3D = Tuple[float, float, float]
BoundingBox = Tuple[float, float, float, float]


# 数据模型的稳定性约定：
#
# - Point3D 始终是 WCS (x,y,z)，即使二维图纸也显式保留 z=0；
# - BoundingBox 始终是 WCS 轴对齐 (min_x,min_y,max_x,max_y)；
# - 检测阶段只填识别信息，重构成功后才写 reconstructed_block；
# - 所有对外字典必须能被 allow_nan=False 的严格 JSON 编码器接受；
# - dataclass 主字段保持精简，兼容字段只在属性或 to_dict 中提供；
# - 统计字段可由 results 推导，refresh_counts 是唯一统一刷新入口。
def _json_compatible(value: Any) -> Any:
    """递归转换为 ``json.dumps`` 可接受的值。

    CAD 文件偶尔会携带 NaN/Infinity。严格 JSON 不接受这些值，因此审计结果
    中把它们转换为 ``None``，避免最终交付的 JSON 只能被 Python 自己读取。
    """

# 递归顺序先处理 dataclass，再处理容器，确保嵌套 Tolerance/Options 也被清洗。
# dict key 统一转字符串，符合 JSON 对对象键的约束；tuple/set 输出为数组。
# 仅非有限 float 转 None，正常整数、布尔值和字符串保持原值与精度。
# 该函数不修改传入对象，审计序列化不会反向污染后续 CAD 处理状态。
    if is_dataclass(value):
        return _json_compatible(asdict(value))
    if isinstance(value, dict):
        return {str(key): _json_compatible(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_compatible(item) for item in value]
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


@dataclass
class Tolerance:
    """尺寸公差。

    ``upper`` 和 ``lower`` 都是相对名义值的偏差；例如 ``10 +0.2/-0.1``
    表示 upper=0.2、lower=-0.1。``notation`` 用于区分对称、非对称和极限
    尺寸，``raw`` 保留原文以便人工审计。
    """

    upper: Optional[float] = None
    lower: Optional[float] = None
    raw: str = ""
    notation: str = "none"

    def to_dict(self) -> Dict[str, Any]:
# 统一走严格 JSON 清洗，可容忍损坏 CAD 样式中出现 NaN/Infinity 偏差。
        return _json_compatible(asdict(self))


@dataclass
class ProcessingOptions:
    """一次识别/重构任务的稳定配置。"""

    target_layer: str = "Dim_Reconstruct_Layer"
    association_tolerance: float = 1.0
    cluster_radius_factor: float = 8.0
    orphan_only: bool = True
    min_confidence: float = 0.60

    def __post_init__(self) -> None:
# 入口处一次性规范化配置，热路径无需反复转换字符串或检查范围。
# target_layer 去除首尾空白但保留大小写，写回 CAD 时使用用户指定名称。
# association_tolerance 使用图纸单位且允许 0，代表必须精确落在参考几何上。
# cluster_radius_factor 必须为正，否则散件邻域没有明确几何含义。
# min_confidence 是概率式分数阈值，严格限制在闭区间 [0,1]。
# ValueError 信息面向中文 GUI/CLI 用户，可直接进入友好错误报告。
        self.target_layer = str(self.target_layer).strip()
        if not self.target_layer:
            raise ValueError("target_layer 不能为空")
        self.association_tolerance = float(self.association_tolerance)
        self.cluster_radius_factor = float(self.cluster_radius_factor)
        self.min_confidence = float(self.min_confidence)
        # NaN 会让所有大小比较都返回 False，Infinity 又会把整图纳入同一邻域；
        # 两者都可能绕过下方范围检查并导致批量误重构，必须在模型边界硬拒绝。
        if not math.isfinite(self.association_tolerance):
            raise ValueError("association_tolerance 必须是有限数")
        if not math.isfinite(self.cluster_radius_factor):
            raise ValueError("cluster_radius_factor 必须是有限数")
        if not math.isfinite(self.min_confidence):
            raise ValueError("min_confidence 必须是有限数")
        if self.association_tolerance < 0.0:
            raise ValueError("association_tolerance 不能小于 0")
        if self.cluster_radius_factor <= 0.0:
            raise ValueError("cluster_radius_factor 必须大于 0")
        if not 0.0 <= self.min_confidence <= 1.0:
            raise ValueError("min_confidence 必须位于 0 到 1 之间")

    def to_dict(self) -> Dict[str, Any]:
# 配置随每份 ProcessingReport 固化，保证离线审计可以复现实验阈值。
        return _json_compatible(asdict(self))


@dataclass
class DimensionResult:
    """一个尺寸标注的结构化识别结果。

    ``source_entity_type`` 是面向 CAD 的类型（``DIMENSION`` / ``INSERT`` /
    ``EXPLODED``），``source_type`` 是面向业务的来源（``native`` / ``block`` /
    ``exploded``）。散件结果的 ``source_handles`` 包含候选簇内的所有实体；块
    结果则以块引用本身的 handle 为准，便于后续安全改层而不误删块内定义。
    """

    source_handles: List[str] = field(default_factory=list)
    source_entity_type: str = "EXPLODED"
    source_type: str = "exploded"
    kind: str = "unknown"
    bbox: BoundingBox = (0.0, 0.0, 0.0, 0.0)
    measurement_points: List[Point3D] = field(default_factory=list)
    value: Optional[float] = None
    tolerance: Optional[Tolerance] = None
    is_orphan: bool = True
    confidence: float = 0.0
    text: str = ""
    source_is_insert: bool = False
    reconstructed_block: Optional[str] = None
    error: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
# handle 规范成字符串并丢弃空项；空 handle 通常属于只读虚拟实体，不能重构。
# source_entity_type 用 DXF 常见大写，source_type/kind 用业务层小写，便于查询。
# bbox 强制四个浮点并验证长度，防止坐标字段顺序或数量错误悄悄进入报告。
# measurement_points 强制三维浮点 tuple，落实跨模块 WCS 数据契约。
# confidence 在模型边界钳制到 0..1，调用方加权时的轻微溢出不会污染 API。
# value 保留 None 表示未知；已知值只转 float，不在模型层改变正负语义。
        self.source_handles = [str(handle) for handle in self.source_handles if handle]
        self.source_entity_type = str(self.source_entity_type or "EXPLODED").upper()
        self.source_type = str(self.source_type or "exploded").lower()
        self.kind = str(self.kind or "unknown").lower()
        self.bbox = tuple(float(item) for item in self.bbox)  # type: ignore[assignment]
        if len(self.bbox) != 4:
            raise ValueError("bbox 必须是 (min_x, min_y, max_x, max_y)")
        self.measurement_points = [
            (float(point[0]), float(point[1]), float(point[2]))
            for point in self.measurement_points
        ]
        self.confidence = max(0.0, min(1.0, float(self.confidence)))
        if self.value is not None:
            self.value = float(self.value)

    @property
    def classification(self) -> str:
        """兼容调用方常用的分类字段名。"""

# 主字段 kind 是内部统一名称；classification 只读别名避免维护两份可分叉状态。
        return self.kind

    @property
    def measurement(self) -> Optional[float]:
        """兼容调用方常用的测量值字段名。"""

# measurement 与 value 指向同一语义，保留旧版 API 消费者的字段约定。
        return self.value

    @property
    def native(self) -> bool:
# 原生性由来源语义推导，不额外存布尔字段，避免反序列化后出现互相矛盾值。
        return self.source_type == "native"

    def to_dict(self) -> Dict[str, Any]:
# 先序列化主字段并递归清洗，再注入三个兼容别名；磁盘报告和 API 完全一致。
# metadata 可包含点、距离和第三方数值，递归清洗保证其中非有限值不会破坏 JSON。
        data = _json_compatible(asdict(self))
        # 两个别名可让旧版审计/前端直接消费，同时不改变 dataclass 的主字段。
        data["classification"] = self.classification
        data["measurement"] = _json_compatible(self.measurement)
        data["native"] = self.native
        return data


@dataclass
class ProcessingReport:
    """一次文件处理的汇总报告。"""

# Report 同时承载业务结果、性能统计和可恢复错误，不把失败简化为异常堆栈。
# success=False 时 output_path 可能只是目标计划路径；也可能是 CAD 已完整提交、但
# 调用方显式要求的 JSON 报告写失败。管线始终保证不会发布半成品 CAD 文件。
# warnings 表示已降级但完成，errors 表示交付未成功；两者均面向最终用户。
    input_path: str = ""
    output_path: Optional[str] = None
    success: bool = True
    options: ProcessingOptions = field(default_factory=ProcessingOptions)
    results: List[DimensionResult] = field(default_factory=list)
    total_entities: int = 0
    candidate_count: int = 0
    detected_count: int = 0
    orphan_count: int = 0
    reconstructed_count: int = 0
    skipped_count: int = 0
    elapsed_seconds: float = 0.0
    warnings: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    # 检测到但因所有权/兼容性保护而未进入 results 的候选采用结构化元数据记录。
    # 这类 fail-closed 跳过不使整份 CAD 失败，调用方仍可定位源 handle 和原因。
    skipped_candidates: List[Dict[str, Any]] = field(default_factory=list)
    audit_path: Optional[str] = None

    @property
    def dimensions(self) -> List[DimensionResult]:
        """``results`` 的向后兼容别名。"""

# 返回同一列表对象，使旧代码追加 dimensions 时与新代码读取 results 保持同步。
        return self.results

    @dimensions.setter
    def dimensions(self, value: List[DimensionResult]) -> None:
# setter 支持旧调用方整体替换，但内部仍只保存 results 一份真值来源。
        self.results = value

    @property
    def duration_ms(self) -> float:
# 内部用秒与 perf_counter 对齐，对外额外提供前端更常用的毫秒别名。
        return float(self.elapsed_seconds) * 1000.0

    def refresh_counts(self) -> None:
        """根据结果刷新可推导的统计字段。"""

# detected_count 是最终保留结果数；orphan_count 依据语义判定；
# reconstructed_count 只统计已写入唯一块名的结果，不把“检测到”混作“已修改”。
# candidate_count/skipped_count 依赖检测过程上下文，不能从结果列表准确反推，故不改。
        self.detected_count = len(self.results)
        self.orphan_count = sum(1 for item in self.results if item.is_orphan)
        self.reconstructed_count = sum(
            1 for item in self.results if bool(item.reconstructed_block)
        )

    def to_dict(self) -> Dict[str, Any]:
# asdict 的默认递归不会注入 DimensionResult 的兼容别名，因此显式重建结果序列。
# results 与 dimensions 指向内容相同的序列，旧/新消费者读取任一字段都无信息差。
# duration_ms 是派生显示值，elapsed_seconds 仍作为高精度主字段保留。
        data = _json_compatible(asdict(self))
        # results/dimensions 使用同一份完整序列（含兼容别名），保证磁盘报告与
        # API 消费者无论读取哪个字段都得到完全相同的值。
        serialized_results = [item.to_dict() for item in self.results]
        data["results"] = serialized_results
        data["dimensions"] = serialized_results
        data["duration_ms"] = self.duration_ms
        return data


__all__ = [
    "BoundingBox",
    "DimensionResult",
    "Point3D",
    "ProcessingOptions",
    "ProcessingReport",
    "Tolerance",
]
