"""原生与图形化尺寸标注识别器。

识别分为三条互不混淆的路径：

1. 原生 ``DIMENSION``：直接读取定义点与 ``get_measurement()``；
2. ``INSERT`` 块：在虚拟 WCS 实体中识别文字和尺寸图元，但源 handle 保留块引用；
3. 散件：以尺寸文字为种子做局部聚类，再用符号、线/弧和箭头证据分类。

LEADER、MLEADER、TOLERANCE 和中心线在候选生成阶段即被排除。最终再用测量点
与非标注几何的距离判断是否“游离”，而不是简单地把所有散件都视为游离。
"""

import math
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .geometry import (
    EPSILON,
    Segment,
    angle_between,
    as_point3,
    bbox_center,
    bbox_diagonal,
    bbox_distance,
    closest_pair_to_distance,
    distance_2d,
    entities_bbox,
    entity_bbox,
    entity_handle,
    entity_layer,
    entity_segments,
    entity_text,
    entity_type,
    farthest_pair,
    is_interference_entity,
    is_reference_geometry,
    midpoint,
    point_entity_distance,
    point_segment_distance,
    safe_dxf_attr,
    segment_intersection,
    text_height,
    unique_points,
    virtual_entities,
)
from .models import BoundingBox, DimensionResult, Point3D, ProcessingOptions, Tolerance
from .textparse import ParsedDimensionText, parse_dimension_text


# 识别器的核心约束：
#
# - 分类只允许任务书规定的五类业务尺寸；DXF 的 ALIGNED 在输出端归入 linear。
# - 所有返回点均是 WCS 坐标，不能把块定义中的局部坐标直接暴露给重构器。
# - “看起来像尺寸”与“仍挂靠零件”是两个独立问题，前者由候选证据判断，
#   后者由测量关键点到参考几何的距离判断。
# - 原生 DIMENSION 的定义点是最高可信证据；只有散件或普通块才需要启发式恢复。
# - 文本符号是类型先验，几何匹配是交叉验证，任一单独证据都不足以证明散件尺寸。
# - LEADER、MLEADER、TOLERANCE、中心线均属于明确干扰项，不能进入尺寸图元簇。
#
# 五类尺寸的证据矩阵：
#
# 1. linear（含 DXF aligned）
#    - 原生：group 70 基础类型 0/1，defpoint2 与 defpoint3 是被测端点；
#    - 图形：纯数字文字只是弱证据，还必须有双箭头或尺寸线两端的双界线；
#    - 点位：输出两个界线落点，点间距离用于和名义值交叉验证；
#    - 挂靠：两个端点都必须落在参考几何容差内，缺任一端即为游离。
#
# 2. radius
#    - 原生：基础类型 4，defpoint/defpoint4 表达圆心和圆周点；
#    - 图形：文字须有 R/RAD 语义，且邻域必须出现圆或圆弧上下文；
#    - 点位：输出圆心和一个圆周点，优先保留原引线方向；
#    - 挂靠：只验证圆周点，圆心位于空白区域是合法情况。
#
# 3. diameter
#    - 原生：基础类型 3，与 radius 共用定义点但数值是两倍半径；
#    - 图形：文字须有 Ø/Φ/DIA 语义，且必须有圆或圆弧上下文；
#    - 点位：输出圆周相对两点，点间距离等于直径；
#    - 挂靠：两端均需关联圆周或相关零件几何。
#
# 4. angular
#    - 原生：基础类型 2/5，分别表示两直线角度和三点角度；
#    - 图形：°/DEG 是类型证据，还需角度弧加两射线或双箭头；
#    - 点位：固定为顶点、第一射线点、第二射线点；
#    - 挂靠：验证两射线点，理论交点可能位于有限零件线段之外。
#
# 5. ordinate
#    - 原生：基础类型 6，group 70 bit 64 区分 X/Y 坐标；
#    - 图形：X/Y/Z 前缀提供类型证据，并要求折弯引线或箭头结构；
#    - 点位：保存原点/引线信息及特征端点，不把引线长度当坐标值；
#    - 挂靠：只验证特征端点，并兼容 group 51 写出差异的备选 WCS 点。
#
# 三种来源的可信顺序与修改边界：
#
# - native：读取实体定义点，不从显示块猜测；重构时替换 DIMENSION 自身；
# - block：虚拟展开只为识别，source handle 永远是外层 INSERT；
# - exploded：以文字为种子，仅删除通过结构门禁且进入候选簇的实体；
# - reference：零件几何只参与挂靠，不进入 source_handles，不能被重构删除；
# - target layer：上次重构产物不再作为参考或新候选，保证重复运行幂等。
#
# 坐标边界：
#
# - 模型空间原生定义点按 WCS 读取；
# - INSERT 子图元只通过 ezdxf.virtual_entities() 获取，旋转/缩放均已应用；
# - bbox 和点位都在 WCS 输出，块定义局部坐标不会越过 detector 边界；
# - 关联容差在 WCS 图纸单位中计算，不按像素、文字高度或屏幕缩放解释；
# - 二维机械测量使用 XY 距离，Z 仍保留在 Point3D 中供审计与无损传递。
#
# 下面的映射使用 DXF DIMENSION 基础类型，也就是 group code 70 的低四位。
# 高位是坐标轴、用户文字位置等标志位，必须保留给各类型的专门逻辑处理。
NATIVE_DIMENSION_KIND = {
    0: "linear",
    1: "aligned",
    2: "angular",
    3: "diameter",
    4: "radius",
    5: "angular",
    6: "ordinate",
}

TEXT_TYPES = {"TEXT", "MTEXT", "ATTRIB", "ATTDEF"}
# 图形候选集合刻意不包含 ELLIPSE/SPLINE：它们可以作为被标注参考几何，
# 却通常不是尺寸线、界线或箭头的组成部分。这样可减少零件轮廓被吸入散件簇。
GRAPHIC_TYPES = {
    "LINE",
    "LWPOLYLINE",
    "POLYLINE",
    "ARC",
    "CIRCLE",
    "SOLID",
    "TRACE",
    "3DFACE",
    "POINT",
    "REGION",
}


POINT_ROLES = {
    "linear": ("start", "end"),
    "radius": ("center", "edge"),
    "diameter": ("edge_a", "edge_b"),
    "angular": ("vertex", "ray_a", "ray_b"),
    "ordinate": ("origin", "feature"),
}


def _point_roles(kind: str, count: int) -> List[str]:
    """为测量点生成与五类业务语义一致的稳定角色名。"""

    known = list(POINT_ROLES.get(kind, ()))
    if count <= len(known):
        return known[:count]
    return known + ["point_%d" % (index + 1) for index in range(len(known), count)]


# 输出 handle 是重构阶段删除/替换实体的唯一稳定键。
# 同一虚拟实体或属性可能经多条遍历路径出现，因此这里保持首次出现顺序并去重；
# 空 handle 代表尚未入数据库的虚拟对象，不能当成可删除的源实体传给重构器。
def _deduplicated_handles(entities: Iterable[Any]) -> List[str]:
    result = []
    seen = set()
    for entity in entities:
        handle = entity_handle(entity)
        if handle and handle not in seen:
            result.append(handle)
            seen.add(handle)
    return result


# 该格式化文本只用于原生 DIMENSION 没有显式覆盖文字时的审计展示。
# 它不回写 CAD，也不参与类型判断，因此不会因显示精度改变真实测量值。
# 半径、直径和角度使用行业通用前后缀，线性/坐标值则保持纯数字。
def _format_measurement(kind: str, value: Optional[float]) -> str:
    if value is None:
        return ""
    prefix = {"radius": "R", "diameter": "Ø"}.get(kind, "")
    suffix = "°" if kind == "angular" else ""
    # ``%g`` 已会移除小数末尾的无效零；额外 rstrip 会把整数 10 错写成 1。
    rendered = "%.12g" % value if value else "0"
    return "%s%s%s" % (prefix, rendered, suffix)


# CAD 扩展字典和第三方写出器可能给出字符串、Decimal、NaN 或 Infinity。
# 非有限值不能进入距离计算和严格 JSON；统一折叠为 None 让调用方走几何回退。
def _safe_float(value: Any) -> Optional[float]:
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError, OverflowError):
        return None


# 原生实体优先调用 ezdxf 对各 DIMENSION 子类实现的 get_measurement()。
# 该 API 已考虑标注比例、旋转和定义点语义，比自行读取 displayed text 更可靠。
# 坐标标注返回的是向量而非标量；group 70 的 bit 64 决定取 X 还是 Y 分量。
# 其余四类尺寸按长度/角度的绝对量输出，避免定义点顺序产生负值。
# 捕获实体级异常后返回 None，由调用方以 WCS 定义点重新计算，不影响整图处理。
def _native_measurement(entity: Any, dimtype: int) -> Optional[float]:
    getter = getattr(entity, "get_measurement", None)
    if callable(getter):
        try:
            measured = getter()
            if dimtype == 6:
                vector = as_point3(measured)
                # DXF group 70 的 bit 64 表示 X 型坐标标注，否则为 Y 型。
                raw_type = int(safe_dxf_attr(entity, "dimtype", dimtype) or dimtype)
                return vector[0] if raw_type & 64 else vector[1]
            number = _safe_float(measured)
            if number is not None:
                return abs(number) if dimtype != 6 else number
        except (AttributeError, TypeError, ValueError, ArithmeticError):
            pass
    return None


def _native_scale_factor(entity: Any, kind: str) -> float:
    """读取当前尺寸实例实际生效的 DIMLFAC。"""

    # get_measurement() 返回定义点的原始几何量，不会应用显示用的 DIMLFAC。
    # 角度单位由 DIMAUNIT 等属性控制，DIMLFAC 只应用在线性量（含坐标/径向）。
    if kind == "angular":
        return 1.0
    override_getter = getattr(entity, "override", None)
    if not callable(override_getter):
        return 1.0
    try:
        factor = _safe_float(override_getter().get("dimlfac", 1.0))
        return factor if factor is not None else 1.0
    except (AttributeError, TypeError, ValueError, ArithmeticError):
        return 1.0


# DXF 点属性可能是 Vec2、Vec3 或缺失值；统一入口保证下游永远收到 Point3D。
# 此处不实施 UCS/OCS 变换，因为 DIMENSION 定义点按照 DXF 规范已经位于 WCS。
def _dxf_point(entity: Any, attribute: str) -> Point3D:
    return as_point3(safe_dxf_attr(entity, attribute, None))


def _native_points(entity: Any, dimtype: int) -> List[Point3D]:
    """按 DXF DIMENSION 类型恢复真正的测量定义点。"""

# 线性与对齐尺寸：defpoint2/3 是两条界线对应的被测端点；defpoint 只是尺寸线位置。
# 因而不能拿文字插入点或尺寸线中点替代，否则“是否挂靠”会被错误判定。
    if dimtype in {0, 1}:
        return [_dxf_point(entity, "defpoint2"), _dxf_point(entity, "defpoint3")]
    if dimtype in {3, 4}:
        # 直径为圆周两端，半径为圆心到圆周；两者均存于 defpoint/defpoint4。
        return [_dxf_point(entity, "defpoint"), _dxf_point(entity, "defpoint4")]
    if dimtype == 5:
        # 三点角度标注：defpoint4 为顶点，defpoint2/3 分别在两条射线上。
        return [
            _dxf_point(entity, "defpoint4"),
            _dxf_point(entity, "defpoint2"),
            _dxf_point(entity, "defpoint3"),
        ]
    if dimtype == 2:
        # 两直线角度标注分别由 (defpoint2, defpoint3) 与
        # (defpoint4, defpoint) 定义；把无限直线交点作为重构顶点。
        first = (_dxf_point(entity, "defpoint2"), _dxf_point(entity, "defpoint3"))
        second = (_dxf_point(entity, "defpoint4"), _dxf_point(entity, "defpoint"))
# 两直线角度尺寸的四个定义点可能位于射线的任意位置；先求延长线交点，
# 再选择离交点较远的端点作为方向点，可以抵抗端点顺序和短界线差异。
# 平行或损坏数据不存在稳定交点时，以两条定义线首点的中点作为可审计回退。
        vertex = segment_intersection(first, second, extend=True)
        if vertex is None:
            vertex = midpoint(first[0], second[0])
        first_ray = max(first, key=lambda point: distance_2d(point, vertex))
        second_ray = max(second, key=lambda point: distance_2d(point, vertex))
        return [vertex, first_ray, second_ray]
    if dimtype == 6:
        # 坐标标注的 defpoint 是原点，defpoint2 是被测特征点。
        return [_dxf_point(entity, "defpoint"), _dxf_point(entity, "defpoint2")]
    return []


# 用测量点回算数值只承担容错职责，不覆盖 get_measurement() 的权威结果。
# 角度点序约定为 [顶点, 第一射线点, 第二射线点]；其他类型取前两个点距离。
# 这里使用二维距离，是因为机械图尺寸投影在当前绘图平面，Z 只为坐标完整性保留。
def _measurement_from_points(kind: str, points: Sequence[Point3D]) -> Optional[float]:
    if kind == "angular" and len(points) >= 3:
        first = (
            points[1][0] - points[0][0],
            points[1][1] - points[0][1],
            points[1][2] - points[0][2],
        )
        second = (
            points[2][0] - points[0][0],
            points[2][1] - points[0][1],
            points[2][2] - points[0][2],
        )
        return angle_between(first, second)
    if len(points) >= 2:
        return distance_2d(points[0], points[1])
    return None


# 公差来源有明确优先级：显示文字中的显式公差优先于 DIMSTYLE override。
# 原因是用户覆盖文字表达的是该尺寸实例的最终语义，而样式可能只是全局默认值。
# DIMTOL/DIMLIM 决定是否启用公差，DIMTP/DIMTM 分别保存上、下偏差的幅值。
# 内部模型始终采用“相对名义值”的有符号下偏差，故 DIMTM 要转为负数。
# 对称性用 EPSILON 判断，避免浮点写出噪声把 ±0.1 误分成非对称公差。
def _native_tolerance(entity: Any, parsed: ParsedDimensionText) -> Optional[Tolerance]:
    if parsed.tolerance is not None:
        return parsed.tolerance
    override_getter = getattr(entity, "override", None)
    if not callable(override_getter):
        return None
    try:
        override = override_getter()
        enabled = bool(override.get("dimtol", 0) or override.get("dimlim", 0))
        if not enabled:
            return None
        upper = abs(float(override.get("dimtp", 0.0) or 0.0))
        lower = -abs(float(override.get("dimtm", upper) or upper))
        notation = "limits" if bool(override.get("dimlim", 0)) else (
            "symmetric" if abs(upper + lower) <= EPSILON else "asymmetric"
        )
        return Tolerance(upper=upper, lower=lower, raw="DIMSTYLE", notation=notation)
    except (AttributeError, TypeError, ValueError, ArithmeticError):
        return None


# 验收要求 bbox 为 WCS 轴对齐范围。已渲染 DIMENSION 的匿名块能覆盖文字和箭头，
# 未渲染或损坏实体则可能只得到零盒，因此必须把权威定义点合并进最终包围盒。
# 这种合并既不会遗漏被测端点，也避免依赖特定 ezdxf 版本是否自动 render()。
def _native_bbox(entity: Any, points: Sequence[Point3D]) -> BoundingBox:
    bbox = entity_bbox(entity)
    # 未调用 render() 的新建 DIMENSION 可能没有匿名图形块，此时 entity_bbox
    # 只有零盒；定义点仍足以提供一个正确且非空的 WCS 包围盒。
    if points:
        point_box = (
            min(point[0] for point in points),
            min(point[1] for point in points),
            max(point[0] for point in points),
            max(point[1] for point in points),
        )
        if bbox == (0.0, 0.0, 0.0, 0.0):
            return point_box
        return (
            min(bbox[0], point_box[0]),
            min(bbox[1], point_box[1]),
            max(bbox[2], point_box[2]),
            max(bbox[3], point_box[3]),
        )
    return bbox


# 块名只作为弱类型提示，不能单独生成尺寸候选。
# 支持常见中英文工程命名是为了在属性文字只含数字时补足类型语义；
# 最终仍需块内可解析文字、尺寸图元和测量点证据共同通过置信度阈值。
# ordinate 必须排在通用 DIM 标记之前，避免 COORD_DIM 之类名称被归为 linear。
def _block_kind(name: str) -> Optional[str]:
    upper = name.upper()
    markers = (
        ("ordinate", ("ORDINATE", "COORD", "ZUOBIAO", "坐标")),
        ("diameter", ("DIAMETER", "DIAM", "DIA", "直径")),
        ("radius", ("RADIUS", "RAD", "半径")),
        ("angular", ("ANGULAR", "ANGLE", "角度")),
        ("linear", ("LINEAR", "ALIGNED", "DIM", "线性")),
    )
    for kind, names in markers:
        if any(marker in upper for marker in names):
            return kind
    return None


def _is_reconstructed_insert(entity: Any) -> bool:
    """识别本系统生成的唯一尺寸块引用。"""

    # 不能仅按 Dim_Reconstruct_Layer 排除：用户可能已在同名层放置真实零件。
    # 重构器生成块名具有稳定 DIM_RECON_ 前缀，配合 INSERT 类型即可识别
    # 本系统产物，又不会让普通 LINE/CIRCLE 因图层重名而失去挂靠资格。
    return entity_type(entity) == "INSERT" and str(
        safe_dxf_attr(entity, "name", "") or ""
    ).upper().startswith("DIM_RECON_")


def _segment_points(entities: Sequence[Any]) -> Tuple[List[Segment], List[Point3D]]:
# 先把 LINE、折线和箭头面等统一降维为线段，再抽取唯一端点。
# 测量点恢复只依赖这一中间表示，因此不会耦合具体 DXF 实体实现。
# 1e-5 去重阈值只消除同一拓扑点的写出抖动，不承担挂靠容差的业务含义。
# 原实体仍由调用方保留，用于 bbox、handle 和干扰项审计。
    segments = []
    for entity in entities:
        segments.extend(entity_segments(entity))
    points = unique_points(
        [point for segment in segments for point in segment],
        tolerance=1.0e-5,
    )
    return segments, points


# 构件分割安全模型：
#
# _loose_graphics() 产生的是“发现邻域”，不是“允许删除集合”。文字附近很可能
# 同时存在零件轮廓、表格线或其他尺寸，若把整个邻域写入 source_handles，
# 重构器会忠实地删除这些无关实体。因此候选通过结构门禁之后必须再做一次
# 类型化分割，只把实际参与该尺寸的最小图元集交给重构器。
#
# 线性尺寸的最小集合：
#
# - 一条长度接近名义值、且两端具有最多结构证据的尺寸线；
# - 尺寸线每端至多一条明显不平行、与端点相接的界线；
# - 每个端点至多一个最近的小型箭头；
# - 大闭合折线即使含三条合适边，也视为表格/轮廓负证据；
# - 其余同层、同半径内的平行线或零件边保持在原布局中。
#
# 径向与直径尺寸的最小集合：
#
# - 一条长度最符合名义量的径向/直径引线；
# - radius 至多一个箭头，diameter 至多两个箭头；
# - CIRCLE 和 ARC 作为被测对象/上下文，绝不进入删除集合；
# - 圆心与半径一致性由挂靠拓扑另行验证，不靠“把圆收进块”证明。
#
# 角度尺寸的最小集合：
#
# - 与恢复出的两条射线方向最一致的两个源线段实体；
# - 圆心最接近理论顶点的一个标注弧；
# - 靠近两射线点的至多两个箭头；
# - 其他相交线和邻近圆弧不因落在聚类半径内被消费。
#
# 坐标尺寸的最小集合：
#
# - 一条最长主引线及至多一个与其端点连通的折弯段；
# - 至多一个最近箭头；
# - 普通 POINT/零件特征只参与挂靠，不进入标注构件。
#
# 所有选择器保留源实体对象而非只保留 Segment。一个 POLYLINE 的某一边入选时，
# 重构必须复制该实体整体；尝试局部拆边会改变视觉和拓扑，违反无损交付要求。
# 对象身份去重保持首次证据顺序，最终 handle 顺序和块命名因此可复现。
# 选择器失败返回空集合，上游跳过候选，安全优先于勉强输出不完整尺寸。
#
def _unique_entities(entities: Iterable[Any]) -> List[Any]:
    """按对象身份去重并保持图元选择顺序。"""

    result = []
    seen: Set[int] = set()
    for entity in entities:
        identity = id(entity)
        if identity not in seen:
            result.append(entity)
            seen.add(identity)
    return result


def _is_closed_polyline(entity: Any) -> bool:
    """统一读取新旧折线的闭合标志。"""

    return entity_type(entity) in {"LWPOLYLINE", "POLYLINE"} and bool(
        getattr(entity, "closed", False)
        or int(safe_dxf_attr(entity, "flags", 0) or 0) & 1
    )


def _is_arrow_graphic(entity: Any, scale_hint: float) -> bool:
    """判断单个图元是否符合尺寸箭头的尺寸与封闭形态。"""

    maximum = max(scale_hint * 3.5, 1.0e-4)
    kind = entity_type(entity)
    diagonal = bbox_diagonal(entity_bbox(entity))
    if kind in {"SOLID", "TRACE", "LWPOLYLINE", "POLYLINE"}:
        if diagonal > maximum:
            return False
        if kind in {"LWPOLYLINE", "POLYLINE"}:
            if not _is_closed_polyline(entity):
                return False
        # 自定义箭头必须是三角形。按几何位置去重可兼容闭合折线重复首点，
        # 以及三角 SOLID 常把第三点重复写入第四顶点的 DXF 表示。
        vertices = unique_points(
            [point for segment in entity_segments(entity) for point in segment],
            tolerance=max(diagonal * 1.0e-7, 1.0e-7),
        )
        if len(vertices) != 3:
            return False
        first, second, third = vertices
        twice_area = abs(
            (second[0] - first[0]) * (third[1] - first[1])
            - (second[1] - first[1]) * (third[0] - first[0])
        )
        # 三个共线点只是短折线，不具备箭头面积；尺度化门槛抵抗坐标噪声。
        return twice_area > max(EPSILON, diagonal * diagonal * 1.0e-7)
    if kind == "REGION":
        return EPSILON < diagonal <= maximum
    return False


def _is_large_closed_frame(entity: Any, scale_hint: float) -> bool:
    """识别不能充当尺寸结构的表格/轮廓型大闭合折线。"""

    kind = entity_type(entity)
    if kind not in {"LWPOLYLINE", "POLYLINE"}:
        return False
    return _is_closed_polyline(entity) and bbox_diagonal(entity_bbox(entity)) > max(
        scale_hint * 3.5,
        1.0e-4,
    )


def _segment_records(entities: Sequence[Any]) -> List[Tuple[Any, Segment]]:
    """保留线段到源实体的映射，供构件分割精确选择 source handle。"""

    records = []
    for entity in entities:
        records.extend((entity, segment) for segment in entity_segments(entity))
    return records


def _best_length_record(
    records: Sequence[Tuple[Any, Segment]],
    target: Optional[float],
) -> Optional[Tuple[Any, Segment]]:
    valid = [item for item in records if _segment_length(item[1]) > EPSILON]
    if not valid:
        return None
    if target is None or target <= EPSILON:
        return max(valid, key=lambda item: _segment_length(item[1]))
    return min(
        valid,
        key=lambda item: abs(_segment_length(item[1]) - abs(target)),
    )


def _nearest_arrows(
    graphics: Sequence[Any],
    points: Sequence[Point3D],
    scale_hint: float,
    maximum_count: int,
) -> List[Any]:
    """从候选邻域只选择最靠近尺寸关键点的有限个箭头。"""

    arrows = [entity for entity in graphics if _is_arrow_graphic(entity, scale_hint)]
    if not points:
        return arrows[:maximum_count]
    return sorted(
        arrows,
        key=lambda entity: min(
            distance_2d(bbox_center(entity_bbox(entity)), point) for point in points
        ),
    )[:maximum_count]


def _extension_relation_valid(
    dimension_line: Segment,
    extension_line: Segment,
    text_point: Optional[Point3D],
    scale_hint: float,
) -> bool:
    """验证无箭头界线与尺寸线、文字之间的侧向关系。"""

    if text_point is None:
        return False
    start, end = dimension_line
    vector_x = end[0] - start[0]
    vector_y = end[1] - start[1]
    magnitude = max(_segment_length(dimension_line), EPSILON)

    def signed_offset(point: Point3D) -> float:
        # 二维叉积除以尺寸线长度，得到点到尺寸线的有符号法向距离。
        return (
            vector_x * (point[1] - start[1])
            - vector_y * (point[0] - start[0])
        ) / magnitude

    offsets = [signed_offset(point) for point in extension_line]
    lower, upper = min(offsets), max(offsets)
    text_offset = signed_offset(text_point)
    margin = max(scale_hint * 0.05, 1.0e-5)
    text_beyond_extension = (
        text_offset < lower - margin or text_offset > upper + margin
    )
    # “轻微跨过尺寸线”并非尺寸专属证据：普通 U 形轮廓也可能因绘图误差从
    # y=-0.1 延伸到 y=4。无箭头路径必须进一步证明文字位于界线端点范围之外
    # 的标注侧；文字落在轮廓内部时一律拒绝。双箭头路径不受本判据限制。
    return text_beyond_extension


def _linear_components(
    graphics: Sequence[Any],
    value: Optional[float],
    points: Sequence[Point3D],
    scale_hint: float,
    text_point: Optional[Point3D],
) -> List[Any]:
    """选择线性尺寸线、两端界线及最多两个箭头。"""

    non_arrows = [
        entity
        for entity in graphics
        if not _is_arrow_graphic(entity, scale_hint)
        and not _is_large_closed_frame(entity, scale_hint)
        and not _is_closed_polyline(entity)
    ]
    records = _segment_records(non_arrows)
    arrows = [entity for entity in graphics if _is_arrow_graphic(entity, scale_hint)]

    def evidence_key(item: Tuple[Any, Segment]) -> Tuple[int, int, float, float]:
        _, candidate_line = item
        candidate_vector = (
            candidate_line[1][0] - candidate_line[0][0],
            candidate_line[1][1] - candidate_line[0][1],
            0.0,
        )
        snap = max(scale_hint * 0.8, _segment_length(candidate_line) * 0.02, 1.0e-5)
        extension_sides = 0
        arrow_sides = 0
        for endpoint in candidate_line:
            if any(
                other != item
                and min(
                    angle_between(
                        candidate_vector,
                        (
                            other[1][1][0] - other[1][0][0],
                            other[1][1][1] - other[1][0][1],
                            0.0,
                        ),
                    ),
                    180.0
                    - angle_between(
                        candidate_vector,
                        (
                            other[1][1][0] - other[1][0][0],
                            other[1][1][1] - other[1][0][1],
                            0.0,
                        ),
                    ),
                )
                >= 25.0
                and min(distance_2d(endpoint, point) for point in other[1]) <= snap
                and _extension_relation_valid(
                    candidate_line,
                    other[1],
                    text_point,
                    scale_hint,
                )
                for other in records
            ):
                extension_sides += 1
            if any(
                distance_2d(endpoint, bbox_center(entity_bbox(arrow)))
                <= max(scale_hint * 4.0, snap)
                for arrow in arrows
            ):
                arrow_sides += 1
        length_value = _segment_length(candidate_line)
        length_error = abs(length_value - abs(value)) if value is not None else 0.0
        return (
            max(extension_sides, arrow_sides),
            extension_sides + arrow_sides,
            -length_error,
            length_value,
        )

    record = max(records, key=evidence_key) if records else None
    if record is None:
        return _nearest_arrows(graphics, points, scale_hint, 2)
    dimension_entity, dimension_line = record
    selected = [dimension_entity]
    dimension_vector = (
        dimension_line[1][0] - dimension_line[0][0],
        dimension_line[1][1] - dimension_line[0][1],
        0.0,
    )
    snap = max(scale_hint * 0.8, _segment_length(dimension_line) * 0.02, 1.0e-5)
    for endpoint in dimension_line:
        candidates = []
        for entity, segment in records:
            if entity is dimension_entity and segment == dimension_line:
                continue
            line_vector = (
                segment[1][0] - segment[0][0],
                segment[1][1] - segment[0][1],
                0.0,
            )
            crossing = angle_between(dimension_vector, line_vector)
            crossing = min(crossing, 180.0 - crossing)
            distance_to_end = min(distance_2d(endpoint, point) for point in segment)
            if (
                crossing >= 25.0
                and distance_to_end <= snap
                and _extension_relation_valid(
                    dimension_line,
                    segment,
                    text_point,
                    scale_hint,
                )
            ):
                candidates.append((entity, segment))
        if candidates:
            # 与恢复点逻辑一致，优先跨度最长的界线；同邻域无关短线不会被吞入。
            selected.append(max(candidates, key=lambda item: _segment_length(item[1]))[0])
    selected.extend(_nearest_arrows(graphics, dimension_line, scale_hint, 2))
    return _unique_entities(selected)


def _radial_components(
    kind: str,
    graphics: Sequence[Any],
    value: Optional[float],
    points: Sequence[Point3D],
    scale_hint: float,
) -> List[Any]:
    """选择径向/直径引线与箭头，绝不把被测圆弧收入源集合。"""

    leaders = [
        entity
        for entity in graphics
        if entity_type(entity) not in {"CIRCLE", "ARC"}
        and not _is_arrow_graphic(entity, scale_hint)
    ]
    record = _best_length_record(_segment_records(leaders), value)
    selected = [record[0]] if record is not None else []
    selected.extend(
        _nearest_arrows(graphics, points, scale_hint, 2 if kind == "diameter" else 1)
    )
    return _unique_entities(selected)


def _angular_components(
    graphics: Sequence[Any],
    points: Sequence[Point3D],
    scale_hint: float,
) -> List[Any]:
    """选择两条角度射线、一个标注弧及最多两个箭头。"""

    selected = []
    records = _segment_records(
        [entity for entity in graphics if not _is_arrow_graphic(entity, scale_hint)]
    )
    if len(points) >= 3:
        vertex = points[0]
        for ray_point in points[1:3]:
            ray_vector = (
                ray_point[0] - vertex[0],
                ray_point[1] - vertex[1],
                0.0,
            )
            candidates = []
            for entity, segment in records:
                segment_vector = (
                    segment[1][0] - segment[0][0],
                    segment[1][1] - segment[0][1],
                    0.0,
                )
                alignment = angle_between(ray_vector, segment_vector)
                alignment = min(alignment, 180.0 - alignment)
                endpoint_error = min(
                    distance_2d(ray_point, endpoint) for endpoint in segment
                )
                candidates.append((alignment, endpoint_error, entity))
            if candidates:
                selected.append(min(candidates, key=lambda item: (item[0], item[1]))[2])
        arcs = [entity for entity in graphics if entity_type(entity) == "ARC"]
        if arcs:
            selected.append(
                min(
                    arcs,
                    key=lambda entity: distance_2d(
                        as_point3(safe_dxf_attr(entity, "center")),
                        vertex,
                    ),
                )
            )
    selected.extend(_nearest_arrows(graphics, points[1:3], scale_hint, 2))
    return _unique_entities(selected)


def _ordinate_components(
    graphics: Sequence[Any],
    points: Sequence[Point3D],
    scale_hint: float,
) -> List[Any]:
    """选择坐标标注的主引线、一个相连折弯段和单箭头。"""

    non_arrows = [
        entity for entity in graphics if not _is_arrow_graphic(entity, scale_hint)
    ]
    record = _best_length_record(_segment_records(non_arrows), None)
    selected = [record[0]] if record is not None else []
    if record is not None:
        main_segment = record[1]
        connected = []
        snap = max(scale_hint, 1.0e-5)
        for entity, segment in _segment_records(non_arrows):
            if entity is record[0]:
                continue
            gap = min(
                distance_2d(first, second)
                for first in main_segment
                for second in segment
            )
            if gap <= snap:
                connected.append((gap, entity))
        if connected:
            selected.append(min(connected, key=lambda item: item[0])[1])
    selected.extend(_nearest_arrows(graphics, points, scale_hint, 1))
    return _unique_entities(selected)


def _graphical_components(
    kind: str,
    graphics: Sequence[Any],
    value: Optional[float],
    points: Sequence[Point3D],
    scale_hint: float,
    text_entity: Optional[Any] = None,
) -> List[Any]:
    """把宽松邻域分割成实际参与尺寸结构的最小源图元集合。"""

    if kind == "linear":
        text_point = (
            bbox_center(entity_bbox(text_entity)) if text_entity is not None else None
        )
        return _linear_components(
            graphics,
            value,
            points,
            scale_hint,
            text_point,
        )
    if kind in {"radius", "diameter"}:
        return _radial_components(kind, graphics, value, points, scale_hint)
    if kind == "angular":
        return _angular_components(graphics, points, scale_hint)
    if kind == "ordinate":
        return _ordinate_components(graphics, points, scale_hint)
    return []


# 长度统一在 WCS 的 XY 投影中计算，与机械图纸标注平面一致。
def _segment_length(segment: Segment) -> float:
    return distance_2d(segment[0], segment[1])


# 线性/径向散件通常包含尺寸线、界线和箭头边，不能简单选择最长线。
# 有名义值时，以长度最接近该值的线段作为尺寸线先验；没有数值才选最长线。
# 零长度段不提供方向或跨度证据，预先剔除可避免退化点污染测量点。
def _best_length_segment(segments: Sequence[Segment], target: Optional[float]) -> Optional[Segment]:
    valid = [segment for segment in segments if _segment_length(segment) > EPSILON]
    if not valid:
        return None
    if target is None or target <= EPSILON:
        return max(valid, key=_segment_length)
    return min(valid, key=lambda segment: abs(_segment_length(segment) - abs(target)))


def _extend_to_feature(
    endpoint: Point3D,
    dimension_line: Segment,
    segments: Sequence[Segment],
    snap: float,
) -> Point3D:
    """沿端点附近的尺寸界线寻找真正的被测特征点。"""

# 散件尺寸线的端点常停在箭头处，而真正挂靠点位于垂直界线另一端。
# 算法从尺寸线端点出发，只考察与尺寸线具有明显夹角且近端足够靠近的线段。
# 25° 下限排除共线箭头边和尺寸线碎片；snap 限制避免跨越到附近零件轮廓。
# 多条界线同时满足时选择跨度最长者，其远端最可能是实际被测特征点。
# 若没有可靠界线，保留尺寸线端点而非臆造坐标，后续置信度会相应降低。
    dim_vector = (
        dimension_line[1][0] - dimension_line[0][0],
        dimension_line[1][1] - dimension_line[0][1],
        0.0,
    )
    best = endpoint
    best_length = 0.0
    for segment in segments:
        if segment == dimension_line:
            continue
        line_vector = (
            segment[1][0] - segment[0][0],
            segment[1][1] - segment[0][1],
            0.0,
        )
        crossing_angle = angle_between(dim_vector, line_vector)
        crossing_angle = min(crossing_angle, 180.0 - crossing_angle)
        if crossing_angle < 25.0:
            continue
        near = min(segment, key=lambda point: distance_2d(point, endpoint))
        if distance_2d(near, endpoint) > snap:
            continue
        far = max(segment, key=lambda point: distance_2d(point, endpoint))
        current = distance_2d(near, far)
        if current > best_length:
            best = far
            best_length = current
    return best


def _linear_points(
    entities: Sequence[Any],
    value: Optional[float],
    scale_hint: float,
) -> List[Point3D]:
# 线性尺寸的重构目标是两个被测端点，而不是文字中心或箭头三角形顶点。
# 首选与名义尺寸长度匹配的尺寸线，再沿两端界线外推到零件特征。
# 若候选图元不足以识别尺寸线，则在所有端点中寻找最接近名义值的点对；
# 连名义值也缺失时才以最远点对作为保守几何跨度。
# snap 同时参考文字尺度与尺寸线尺度，使毫米级和大坐标图纸都能稳定工作。
    segments, all_points = _segment_points(entities)
    dimension_line = _best_length_segment(segments, value)
    if dimension_line is None:
        pair = closest_pair_to_distance(all_points, value) if value is not None else farthest_pair(all_points)
        return list(pair) if pair is not None else []
    snap = max(scale_hint * 0.8, _segment_length(dimension_line) * 0.02, 1.0e-5)
    first = _extend_to_feature(dimension_line[0], dimension_line, segments, snap)
    second = _extend_to_feature(dimension_line[1], dimension_line, segments, snap)
    return [first, second]


# 圆/弧数据作为半径、直径判定的强几何证据，以 WCS 圆心和正半径表示。
# 非有限或退化半径不进入候选，防止损坏实体把测量点钉在坐标原点。
def _circle_data(entities: Sequence[Any]) -> List[Tuple[Point3D, float]]:
    circles = []
    for entity in entities:
        if entity_type(entity) not in {"CIRCLE", "ARC"}:
            continue
        radius = _safe_float(safe_dxf_attr(entity, "radius", 0.0))
        if radius is not None and radius > EPSILON:
            circles.append((as_point3(safe_dxf_attr(entity, "center")), radius))
    return circles


def _radial_points(
    kind: str,
    entities: Sequence[Any],
    value: Optional[float],
) -> List[Point3D]:
# 直径与半径虽然都可由 R/Ø 文字符号提示，但其测量点语义不同：
# - diameter 输出圆周相对两端，点间距离等于直径；
# - radius 输出圆心与一个圆周点，点间距离等于半径。
# 对直径，贯穿圆的尺寸线比圆实体更能表达用户选择的测量方向，因此优先线段。
# 对半径，真实圆心是不可替代的关键点，因此圆/弧证据优先于普通引线段。
# 有多个同心或相邻圆时，以半径（或两倍半径）最接近文字值者消歧。
# 圆周点选择靠近理论半径的已有端点，尽可能保留原标注朝向；没有端点才取 +X。
# 最后的点对回退仅在图元严重爆炸或圆弧丢失时使用，并由置信度控制是否输出。
    segments, points = _segment_points(entities)
    circles = _circle_data(entities)
    if kind == "diameter":
        segment = _best_length_segment(segments, value)
        if segment is not None:
            return list(segment)
        if circles:
            centre, radius = min(
                circles,
                key=lambda item: abs(item[1] * 2.0 - (value or item[1] * 2.0)),
            )
            return [
                (centre[0] - radius, centre[1], centre[2]),
                (centre[0] + radius, centre[1], centre[2]),
            ]
    else:
        if circles:
            centre, radius = min(
                circles,
                key=lambda item: abs(item[1] - (value or item[1])),
            )
            if points:
                edge = min(points, key=lambda point: abs(distance_2d(point, centre) - radius))
            else:
                edge = (centre[0] + radius, centre[1], centre[2])
            return [centre, edge]
        segment = _best_length_segment(segments, value)
        if segment is not None:
            return list(segment)
    pair = closest_pair_to_distance(points, value) if value is not None else farthest_pair(points)
    return list(pair) if pair is not None else []


def _angular_points(entities: Sequence[Any], value: Optional[float]) -> List[Point3D]:
# 角度尺寸需要恢复三点：[顶点, 第一射线点, 第二射线点]。
# 候选簇中可能同时含射线、界线、箭头边和角度弧，因此枚举非平行线段对。
# 对每对线先求 WCS 延长线交点，再选距交点更远的端点确定射线方向。
# 评分由“回算角与文字角的误差”及“交点离真实线段的距离”共同组成；
# 前者保证数值语义，后者抑制两条远处无关直线延长后偶然相交的误判。
# 标注可能显示补角，故 measured 与 180-measured 都参与最小误差比较。
# 近于平行的 2° 以内线对无法稳定定义顶点，直接跳过。
# 若只有角度弧而射线丢失，则用圆心及正交半径提供可审计的三点回退。
    segments, _ = _segment_points(entities)
    best_points = None
    best_score = math.inf
    for index, first in enumerate(segments):
        first_vector = (
            first[1][0] - first[0][0],
            first[1][1] - first[0][1],
            0.0,
        )
        for second in segments[index + 1 :]:
            second_vector = (
                second[1][0] - second[0][0],
                second[1][1] - second[0][1],
                0.0,
            )
            angle = angle_between(first_vector, second_vector)
            acute = min(angle, 180.0 - angle)
            if acute <= 2.0:
                continue
            vertex = segment_intersection(first, second, extend=True)
            if vertex is None:
                continue
            first_ray = max(first, key=lambda point: distance_2d(point, vertex))
            second_ray = max(second, key=lambda point: distance_2d(point, vertex))
            measured = angle_between(
                (first_ray[0] - vertex[0], first_ray[1] - vertex[1], 0.0),
                (second_ray[0] - vertex[0], second_ray[1] - vertex[1], 0.0),
            )
            target_error = min(
                abs(measured - (value or measured)),
                abs((180.0 - measured) - (value or measured)),
            )
            # 延长线交点离真实线段太远通常是无关线相交，加入距离惩罚。
            proximity = min(distance_2d(vertex, point) for point in first) + min(
                distance_2d(vertex, point) for point in second
            )
            score = target_error + proximity * 0.01
            if score < best_score:
                best_points = [vertex, first_ray, second_ray]
                best_score = score
    if best_points is not None:
        return best_points
    circles = _circle_data(entities)
    if circles:
        centre, radius = circles[0]
        return [
            centre,
            (centre[0] + radius, centre[1], centre[2]),
            (centre[0], centre[1] + radius, centre[2]),
        ]
    return []


def _ordinate_points(entities: Sequence[Any], value: Optional[float]) -> List[Point3D]:
# 坐标标注的图形通常是一条从特征点到折弯/文字端的引线。
# 散件不保留 DXF ordinate 的轴标志，因此此处仅恢复最长引线的两个端点；
# 挂靠阶段只验证末端特征点，避免要求文字端也落在零件轮廓上。
# value 参数保留统一接口，但坐标值不等于引线长度，不能用其筛选点对。
    segments, points = _segment_points(entities)
    if segments:
        longest = max(segments, key=_segment_length)
        return list(longest)
    pair = farthest_pair(points)
    return list(pair) if pair is not None else []


def _graphical_measurement_points(
    kind: str,
    entities: Sequence[Any],
    value: Optional[float],
    scale_hint: float,
) -> List[Point3D]:
# 这是五类图形重构的唯一分派点，确保 INSERT 和 EXPLODED 使用相同点位语义。
# aligned 已在上游规范化为 linear；unknown 不应猜测，返回空点并降低置信度。
# 所有具体恢复器只接受已经展开到 WCS 的图元，输出也因此天然为 WCS。
# 类型来源仍保留在结果中，重构器无需从点数反推分类。
    if kind == "linear":
        return _linear_points(entities, value, scale_hint)
    if kind in {"radius", "diameter"}:
        return _radial_points(kind, entities, value)
    if kind == "angular":
        return _angular_points(entities, value)
    if kind == "ordinate":
        return _ordinate_points(entities, value)
    return []


def _arrow_count(entities: Sequence[Any], scale_hint: float) -> int:
    """统计实心三角形或很短的闭合折线箭头。"""

# 箭头是“这组线属于尺寸标注”而非普通构造线的独立证据。
# AutoCAD 常以 SOLID/TRACE 表达实心箭头，也可能把自定义箭头爆炸成闭合折线。
# 尺寸阈值随文字高度缩放，避免把零件上的大封闭轮廓算作箭头。
# 此函数只计数，不根据箭头方向分类；方向证据由恢复出的测量点和数值匹配承担。
# CIRCLE 不参与箭头计数，防止圆心标记或孔轮廓虚增置信度。
    # 结构门禁与构件分割必须复用完全相同的箭头定义；否则方块可能用于
    # 提升置信度却不被选择，或被选择后进入 source_handles，形成安全绕过。
    return sum(_is_arrow_graphic(entity, scale_hint) for entity in entities)


def _linear_extension_sides(
    graphics: Sequence[Any],
    value: Optional[float],
    scale_hint: float,
    text_point: Optional[Point3D],
) -> int:
    """返回具备可靠垂直界线证据的尺寸线端点数（0..2）。"""

    # “三条线”本身不是尺寸专属结构：表格、轮廓和折线也很常见。
    # 必须先找出长度接近名义值的尺寸线，再验证其两个端点附近各有一条
    # 与尺寸线明显不平行的界线。两端都成立才构成“双界线”证据。
    segments, _ = _segment_points(graphics)
    dimension_line = _best_length_segment(segments, value)
    if dimension_line is None:
        return 0
    dimension_vector = (
        dimension_line[1][0] - dimension_line[0][0],
        dimension_line[1][1] - dimension_line[0][1],
        0.0,
    )
    snap = max(scale_hint * 0.8, _segment_length(dimension_line) * 0.02, 1.0e-5)
    sides = 0
    for endpoint in dimension_line:
        for segment in segments:
            if segment == dimension_line:
                continue
            segment_vector = (
                segment[1][0] - segment[0][0],
                segment[1][1] - segment[0][1],
                0.0,
            )
            crossing = angle_between(dimension_vector, segment_vector)
            crossing = min(crossing, 180.0 - crossing)
            if crossing < 25.0:
                continue
            if min(distance_2d(endpoint, point) for point in segment) <= snap:
                if not _extension_relation_valid(
                    dimension_line,
                    segment,
                    text_point,
                    scale_hint,
                ):
                    continue
                sides += 1
                break
    return sides


def _has_graphical_dimension_structure(
    parsed: ParsedDimensionText,
    graphics: Sequence[Any],
    scale_hint: float,
    has_circular_context: bool,
    text_entity: Optional[Any] = None,
) -> bool:
    """验证块/散件候选是否含任务五类尺寸的专属图形结构。"""

    # 该门禁位于置信度计算之前，是防止误改块或误删普通几何的安全边界。
    # 纯数字文字即使恰好等于一根零件线长度，也不能仅凭数值吻合成为尺寸。
    # 双箭头与双界线是线性尺寸的强结构证据；径向尺寸还必须有圆/弧上下文。
    arrows = _arrow_count(graphics, scale_hint)
    structural_graphics = []
    for entity in graphics:
        # 大闭合折线通常是表格单元格、标题栏或零件矩形轮廓。它的四条边
        # 会伪造出“一条尺寸线+两条界线”，故不能贡献结构证据。尺寸明显
        # 小于文字尺度的闭合折线仍保留，并由 _arrow_count 识别为自定义箭头。
        if (
            _is_large_closed_frame(entity, scale_hint)
            or _is_closed_polyline(entity)
            or _is_arrow_graphic(entity, scale_hint)
        ):
            continue
        structural_graphics.append(entity)
    segments, _ = _segment_points(structural_graphics)
    kind = parsed.kind
    if kind == "linear":
        text_point = (
            bbox_center(entity_bbox(text_entity)) if text_entity is not None else None
        )
        return arrows >= 2 or _linear_extension_sides(
            structural_graphics,
            parsed.value,
            scale_hint,
            text_point,
        ) >= 2
    if kind in {"radius", "diameter"}:
        return has_circular_context and bool(segments or arrows)
    if kind == "angular":
        has_arc = any(entity_type(entity) == "ARC" for entity in graphics)
        return arrows >= 2 or (has_arc and len(segments) >= 2)
    if kind == "ordinate":
        # 坐标标注通常只有一个箭头；显式 X/Y/Z 前缀承担额外类型证据。
        return (arrows >= 1 and bool(segments)) or len(segments) >= 2
    return False


# 几何一致度把“文字数值”和“恢复点位”连接起来，范围固定为 0..1。
# 相对误差使 0.5 mm 与 5000 mm 的图纸共享同一阈值；分母下限防止除零。
# 角度尺寸同时接受补角，是因为同一两射线在不同标注弧侧可合法显示互补值。
# 一致度只作为置信度的一部分，避免单位缩放或非等比例视图导致候选被绝对否决。
def _geometry_match(kind: str, value: Optional[float], points: Sequence[Point3D]) -> float:
    if value is None or abs(value) <= EPSILON:
        return 0.0
    measured = _measurement_from_points(kind, points)
    if measured is None:
        return 0.0
    error = abs(abs(measured) - abs(value)) / max(abs(value), 1.0e-6)
    if kind == "angular":
        alternate_error = abs(abs(180.0 - measured) - abs(value)) / max(abs(value), 1.0e-6)
        error = min(error, alternate_error)
    return max(0.0, 1.0 - min(error, 1.0))


def _candidate_confidence(
    parsed: ParsedDimensionText,
    kind: str,
    graphics: Sequence[Any],
    points: Sequence[Point3D],
    source_is_insert: bool,
    scale_hint: float,
) -> float:
# 置信度是可解释的多证据加权，而不是训练集外不可审计的黑盒分数：
# - 文本可解析性提供基础证据；
# - R/Ø/°/坐标前缀提供明确类型证据；
# - 至少三条线通常对应尺寸线加两条界线；
# - 一至两个箭头提供标注形态证据；
# - 点位回算值与文字值相符提供几何一致证据；
# - INSERT 块边界是人工组织过的弱先验。
# 缺少测量点会扣分，因为这类候选即使文字像尺寸也无法完成点位重构。
# 分数封顶 0.98，刻意低于原生 DIMENSION 的 0.99，体现来源可信等级。
# 最终是否接受由 ProcessingOptions.min_confidence 统一控制，便于验收集调参。
    segments, _ = _segment_points(graphics)
    arrow_count = _arrow_count(graphics, scale_hint)
    match = _geometry_match(kind, parsed.value, points)
    confidence = 0.30 + parsed.confidence * 0.34
    if kind in {"radius", "diameter", "angular", "ordinate"}:
        confidence += 0.12
    if len(segments) >= 3:
        confidence += 0.12
    elif segments:
        confidence += 0.05
    if arrow_count >= 2:
        confidence += 0.12
    elif arrow_count == 1:
        confidence += 0.06
    confidence += match * 0.12
    if source_is_insert:
        confidence += 0.07
    if not points:
        confidence -= 0.18
    return max(0.0, min(confidence, 0.98))


class DimensionDetector:
    """CAD 尺寸识别器。

    Parameters
    ----------
    doc:
        ezdxf Drawing，或可迭代的 Layout/测试桩。
    options:
        识别阈值与游离判定配置。
    """

    def __init__(self, doc: Any, options: Optional[ProcessingOptions] = None):
# detector 仅保存本次调用的只读图纸视图和统计量，不修改任何 CAD 实体。
# 真正的建块、删源和改层由 reconstructor 在成功识别后以事务方式执行。
# 这种分层保证误识别分析可单独运行，也让检测测试无需模拟写数据库行为。
        self.doc = doc
        self.options = options or ProcessingOptions()
        self.total_entities = 0
        self.candidate_count = 0
        self._layout: Any = None
        self._entities: List[Any] = []
        self._references: List[Any] = []
        self._reference_owner_handles: Dict[int, str] = {}
        # fail-closed 候选不进入 results，但通过这两个字段交给 pipeline 报告。
        self.warnings: List[str] = []
        self.skipped_candidates: List[Dict[str, Any]] = []
        self.skipped_count = 0

    def _resolve_layout(self) -> Any:
# 正常运行传入 ezdxf Drawing；单元测试也允许直接传入可迭代 Layout/实体桩。
# 只在存在可调用 modelspace() 时取模型空间，避免对鸭子类型做版本相关假设。
        modelspace = getattr(self.doc, "modelspace", None)
        if callable(modelspace):
            return modelspace()
        return self.doc

    def detect(self) -> List[DimensionResult]:
        """识别并返回满足配置阈值的尺寸。"""

# 整体流程严格分三遍执行，优先级为原生 DIMENSION、现有 INSERT、散件文字簇。
# 分遍而非一次混合遍历，便于最终按 handle/视觉位置消除同一标注的重复表示。
# reference 集只包含可承载尺寸挂靠的零件几何，并按 DIM_RECON_ 块身份排除
# 上次重构产物；同名目标层里的真实零件几何仍必须具有合法挂靠资格。
        self._layout = self._resolve_layout()
        self._entities = list(self._layout)
        self.total_entities = len(self._entities)
        self._references = []
        self._reference_owner_handles = {}
        for entity in self._entities:
            if _is_reconstructed_insert(entity):
                continue
            owner_handle = entity_handle(entity)
            reference_entities: Iterable[Any]
            if is_reference_geometry(entity):
                reference_entities = (entity,)
            elif entity_type(entity) == "INSERT" and not is_interference_entity(entity):
                # INSERT 本身没有可测边界；展开后才可用块内 LINE/CIRCLE 等
                # WCS 几何验证挂靠。记录父引用 handle，确保检测该 INSERT 自身
                # 时可以排除其全部虚拟子实体，而不误排其他同块引用。
                reference_entities = virtual_entities(entity)
            else:
                reference_entities = ()
            for reference in reference_entities:
                if not is_reference_geometry(reference):
                    continue
                self._references.append(reference)
                self._reference_owner_handles[id(reference)] = owner_handle

        results = []
# 第一遍：原生实体的 DXF 类型和定义点最可靠，无需依赖邻域聚类。
        for entity in self._entities:
            if entity_type(entity) == "DIMENSION":
                result = self._detect_native(entity)
                self.candidate_count += 1
                if result is not None:
                    results.append(result)

# 第二遍：块引用保持整体变换和边界；块内虚拟实体只用于读，不把子 handle
# 当成模型空间可删除实体。干扰块在入口处排除。
        for entity in self._entities:
            if (
                entity_type(entity) == "INSERT"
                and not is_interference_entity(entity)
                and not _is_reconstructed_insert(entity)
            ):
                result = self._detect_insert(entity)
                if result is not None:
                    self.candidate_count += 1
                    protected = self._protected_insert_metadata(entity)
                    if protected is not None:
                        self.skipped_count += 1
                        self.skipped_candidates.append(protected)
                        self.warnings.append(str(protected["reason"]))
                        continue
                    results.append(result)

# 第三遍：对非块文字做散件聚类。随后以来源 handle 和视觉位置双重去重。
# 置信度阈值晚于去重应用，使同源候选总能先保留证据最强的一份。
# orphan_only 只控制最终输出，不改变内部挂靠审计元数据的计算。
        results.extend(self._detect_exploded())
        results = self._deduplicate(results)
        results = [
            result
            for result in results
            if result.confidence >= self.options.min_confidence
            and (not self.options.orphan_only or result.is_orphan)
        ]
        return sorted(results, key=lambda item: (item.bbox[1], item.bbox[0], item.kind))

    def _detect_native(self, entity: Any) -> Optional[DimensionResult]:
# group 70 的低四位是基础类型；高位包含 ordinate X 轴等标志，必须先保留 raw。
# 任务书范围外的 arc-length 等类型不做猜测，直接返回 None。
        raw_type = int(safe_dxf_attr(entity, "dimtype", 0) or 0)
        dimtype = raw_type & 15
        kind = NATIVE_DIMENSION_KIND.get(dimtype)
        if kind is None:
            return None
        if kind == "aligned":
            kind = "linear"
        points = _native_points(entity, dimtype)
# 数值先取实体 API，失败才由点位回算。文字可能是 <> 占位符，不能当数值来源。
        raw_measurement = _native_measurement(entity, dimtype)
        if raw_measurement is None:
            raw_measurement = _measurement_from_points(kind, points)
        scale_factor = _native_scale_factor(entity, kind)
        scaled_measurement = (
            raw_measurement * scale_factor if raw_measurement is not None else None
        )
        if scaled_measurement is not None and kind != "ordinate":
            scaled_measurement = abs(scaled_measurement)
        override_text = str(safe_dxf_attr(entity, "text", "<>") or "<>")
        parsed = parse_dimension_text(
            override_text,
            kind_hint=kind,
            fallback_value=scaled_measurement,
        )
        # 可解析的显式覆盖文字就是用户最终看到的业务尺寸，应优先于几何量；
        # 仅当文字为 <>/空占位时才采用应用 DIMLFAC 后的测量值。
        explicit_override = override_text.strip() not in {"", "<>", "< >"}
        value = (
            parsed.value
            if explicit_override and parsed.is_dimension and parsed.value is not None
            else scaled_measurement
        )
# 实例文字公差和 DIMSTYLE override 在此汇合，输出统一的上下偏差模型。
        tolerance = _native_tolerance(entity, parsed)
        text = parsed.normalized
        if text in {"", "<>", "< >"}:
            text = _format_measurement(kind, value)
        handle = entity_handle(entity)
        metadata: Dict[str, Any] = {
            "dxf_dimtype": raw_type,
            "dimension_base_type": dimtype,
            "raw_measurement": raw_measurement,
            "dimension_scale_factor": scale_factor,
            "scaled_measurement": scaled_measurement,
            "target_layer": self.options.target_layer,
            "output_layer": self.options.target_layer,
            "point_roles": _point_roles(kind, len(points)),
        }
        if dimtype == 6 and len(points) >= 2:
            # 一些 CAD 写出器会把旋转坐标标注的 feature_location 先按 UCS
            # 旋转后再保存到 WCS，而对应的 POINT/零件几何仍保留调用者提供的
            # 世界坐标。保留 DXF 原始定义点作为重构点，同时用 group 51 的
            # horizontal_direction 反算一个关联候选，兼容两种合法写法。
            horizontal = _safe_float(safe_dxf_attr(entity, "horizontal_direction", 0.0)) or 0.0
            if abs(horizontal) > EPSILON:
                origin = points[0]
                vector_x = points[1][0] - origin[0]
                vector_y = points[1][1] - origin[1]
                radians = math.radians(horizontal)
                alternate = (
                    origin[0] + vector_x * math.cos(radians) - vector_y * math.sin(radians),
                    origin[1] + vector_x * math.sin(radians) + vector_y * math.cos(radians),
                    points[1][2],
                )
                metadata["association_alternate_points"] = [alternate]
# 原生实体始终给高置信度，但定义点/数值缺失时降到 0.90 以显式暴露质量差异。
# bbox 包含整个显示图形和定义点，measurement_points 则只保留业务测量点。
# source handle 被加入排除集，避免 virtual DIMENSION 自己“证明”自己已挂靠。
        result = DimensionResult(
            source_handles=[handle] if handle else [],
            source_entity_type="DIMENSION",
            source_type="native",
            kind=kind,
            bbox=_native_bbox(entity, points),
            measurement_points=points,
            value=value,
            tolerance=tolerance,
            is_orphan=True,
            confidence=0.99 if points and value is not None else 0.90,
            text=text,
            source_is_insert=False,
            metadata=metadata,
        )
        result.is_orphan, association = self._is_orphan(result, {handle})
# association 保存命中数、最近距离和阈值，便于验收人员复核每个游离判定。
        result.metadata["association"] = association
        return result

    def _insert_children(self, insert: Any) -> List[Any]:
# virtual_entities 会应用插入点、旋转、缩放和嵌套块变换，返回 WCS 视图。
# ATTRIB 是块引用级对象而非普通块定义实体，部分版本不会随虚拟展开返回，
# 因此显式合并但按对象身份去重，保证属性形式的尺寸文字不丢失。
        children = list(virtual_entities(insert))
        # ATTRIB 的插入点已位于 WCS；不同 ezdxf 版本对 virtual_entities 是否
        # 包含属性定义行为不同，因此在这里显式补齐。
        for attribute in getattr(insert, "attribs", []) or []:
            if attribute not in children:
                children.append(attribute)
        return children

    def _protected_insert_metadata(self, insert: Any) -> Optional[Dict[str, Any]]:
        """BLOCK/BLOCK_RECORD 含扩展字典时返回 fail-closed 跳过信息。"""

        block_name = str(safe_dxf_attr(insert, "name", "") or "")
        handle = entity_handle(insert)
        blocks = getattr(self.doc, "blocks", None)
        getter = getattr(blocks, "get", None)
        # 轻量测试桩可能没有块表；真正 ezdxf Drawing 均提供 blocks.get()。
        if not callable(getter):
            return None
        try:
            source = getter(block_name)
            if source is None:
                return None
            owners = []
            for label, owner in (
                ("BLOCK", getattr(source, "block", None)),
                ("BLOCK_RECORD", getattr(source, "block_record", None)),
            ):
                if owner is None:
                    continue
                marker = getattr(owner, "has_extension_dict", False)
                present = bool(marker() if callable(marker) else marker)
                if present:
                    owners.append(label)
        except Exception as exc:
            # 无法证明扩展字典可安全处理时同样拒绝克隆，不让检查异常退化成放行。
            reason = (
                "跳过 INSERT {}（块 {!r}）：无法安全检查 BLOCK/BLOCK_RECORD "
                "扩展字典（{}），源实体保持不变。"
            ).format(handle or "<无handle>", block_name, exc)
            return {
                "source_handle": handle,
                "block_name": block_name,
                "reason_code": "extension_dictionary_inspection_failed",
                "protected_owners": [],
                "reason": reason,
            }
        if not owners:
            return None
        # 扩展字典中的 OBJECTS 具有严格 owner/handle 关系；当前 ezdxf 没有安全
        # 深拷贝并重新绑定所有权的公开操作，因此绝不尝试别名、赋值或递归复制。
        reason = (
            "跳过 INSERT {}（块 {!r}）：{} 存在扩展字典，当前版本不执行不安全"
            "深拷贝，源实体和块定义保持不变。"
        ).format(handle or "<无handle>", block_name, "/".join(owners))
        return {
            "source_handle": handle,
            "block_name": block_name,
            "reason_code": "protected_extension_dictionary",
            "protected_owners": owners,
            "reason": reason,
        }

    def _detect_insert(self, insert: Any) -> Optional[DimensionResult]:
# INSERT 的检测只读取 WCS 虚拟子实体，不破坏原块。重构阶段会克隆唯一块定义，
# 以免对共享块定义改层导致图中其他非目标引用一并改变。
# 干扰子实体在构造文字/图形证据前排除，中心线和公差框不会贡献置信度。
        children = [child for child in self._insert_children(insert) if not is_interference_entity(child)]
        texts = [child for child in children if entity_type(child) in TEXT_TYPES]
        parsed_texts = []
        block_name = str(safe_dxf_attr(insert, "name", "") or "")
        name_kind = _block_kind(block_name)
# 每段文字独立解析。块名提示仅补充类型，不会把不可解析标题数字变成候选。
        for text_entity in texts:
            parsed = parse_dimension_text(entity_text(text_entity), kind_hint=name_kind)
            if parsed.is_dimension:
                parsed_texts.append((parsed, text_entity))
        if not parsed_texts:
            return None
        # 标题栏和表格块通常含大量孤立数字；除非块名/符号明确指向尺寸类型，
        # 不把这类块当作一个尺寸标注。
        if len(parsed_texts) > 4 and name_kind is None:
            return None
# 一个尺寸块偶尔同时含主值、公差和附注；优先选显式五类符号，其次选解析置信度。
# 这比“第一段数字文字”更能抵抗属性顺序、语言版本和块定义重排。
        parsed, text_entity = max(
            parsed_texts,
            key=lambda item: (
                item[0].kind in {"radius", "diameter", "angular", "ordinate"},
                item[0].confidence,
            ),
        )
        kind = name_kind or parsed.kind
        if kind == "aligned":
            kind = "linear"
# 块内图形已经处于 WCS；同一恢复器也服务散件，使五类点位定义保持一致。
        graphics = [child for child in children if entity_type(child) in GRAPHIC_TYPES]
        scale_hint = text_height(text_entity)
        radius = max(
            scale_hint * self.options.cluster_radius_factor,
            self.options.association_tolerance * 3.0,
            abs(parsed.value or 0.0) * 1.15,
        )
        circular_context = any(
            entity_type(child) in {"CIRCLE", "ARC"} for child in children
        ) or self._has_circular_context(text_entity, radius)
        # 块边界不是尺寸专属证据。普通设备/阀门标签块也常由单根 LINE 和
        # 数字 ATTRIB 组成，只有通过与散件相同的结构门禁才允许改层重构。
        if not _has_graphical_dimension_structure(
            parsed,
            graphics,
            scale_hint,
            circular_context,
            text_entity,
        ):
            return None
        points = _graphical_measurement_points(kind, graphics, parsed.value, scale_hint)
        confidence = _candidate_confidence(parsed, kind, graphics, points, True, scale_hint)
        # 块 bbox 必须取整个块引用的世界坐标范围，而非块定义局部坐标。
        bbox = entity_bbox(insert)
        handle = entity_handle(insert)
# source_handles 只记录模型空间 INSERT handle；internal_source_handles 仅供审计，
# 绝不能让重构器据此删除块定义中的共享实体。
        result = DimensionResult(
            source_handles=[handle] if handle else [],
            source_entity_type="INSERT",
            source_type="block",
            kind=kind,
            bbox=bbox,
            measurement_points=points,
            value=parsed.value,
            tolerance=parsed.tolerance,
            is_orphan=True,
            confidence=confidence,
            text=parsed.normalized,
            source_is_insert=True,
            metadata={
                "block_name": block_name,
                "internal_source_handles": _deduplicated_handles(children),
                "target_layer": self.options.target_layer,
                "output_layer": self.options.target_layer,
                "point_roles": _point_roles(kind, len(points)),
            },
        )
        result.is_orphan, association = self._is_orphan(result, {handle})
        result.metadata["association"] = association
        return result

    def _near_interference(self, text_entity: Any, radius: float) -> bool:
# 有些形位公差框爆炸后文字本身只是普通数字；仅靠文本无法排除。
# 若文字邻近显式 LEADER/MLEADER/TOLERANCE/中心线，就在候选生成阶段拒绝，
# 使用 bbox 距离而非锚点距离可以兼容旋转、多行文字和不一致的对齐点。
# 半径由调用方限制在约五个字高，避免远处中心线否决一个独立尺寸。
        text_box = entity_bbox(text_entity)
        for entity in self._entities:
            if is_interference_entity(entity) and bbox_distance(text_box, entity_bbox(entity)) <= radius:
                return True
        return False

    def _has_circular_context(self, text_entity: Any, radius: float) -> bool:
        """判断径向散件文字邻域中是否存在圆或圆弧证据。"""

        # CIRCLE 在 _loose_graphics() 中会被排除以免重构时删除被测零件，
        # 但仍需在这里作为 R/Ø 文字属于尺寸而非普通说明的上下文证据。
        text_box = entity_bbox(text_entity)
        return any(
            entity_type(entity) in {"CIRCLE", "ARC"}
            and not is_interference_entity(entity)
            and bbox_distance(text_box, entity_bbox(entity)) <= radius
            for entity in self._entities
            if entity is not text_entity
        )

    def _loose_graphics(
        self,
        text_entity: Any,
        parsed: ParsedDimensionText,
        radius: float,
    ) -> List[Any]:
# 散件聚类以文字 bbox 为种子，在自适应半径内收集可组成尺寸的基础图元。
# 先做实体类型/干扰过滤，再按距离收集，保证复杂零件轮廓不会全部进入候选。
# 图层是强但非绝对先验：同层至少两项时优先同层；不足时允许跨层，兼容
# 用户把文字和尺寸线放在不同层的真实工程图。
# 径向类型剔除 CIRCLE，是因为圆通常是被测孔/圆弧而非爆炸尺寸的一部分；
# 挂靠检查仍在 self._references 中看到该圆，因此不会损失“是否贴着圆”的证据。
# ARC 对角度尺寸可能正是标注弧，所以不做同样剔除。
        text_box = entity_bbox(text_entity)
        seed_layer = entity_layer(text_entity).casefold()
        nearby = [
            entity
            for entity in self._entities
            if entity is not text_entity
            and entity_type(entity) in GRAPHIC_TYPES
            and not is_interference_entity(entity)
            and bbox_distance(text_box, entity_bbox(entity)) <= radius
        ]
        same_layer = [entity for entity in nearby if entity_layer(entity).casefold() == seed_layer]
        # 同层图元足够构成标注时优先同层，降低把被标注零件轮廓收入散件簇的概率。
        selected = same_layer if len(same_layer) >= 2 else nearby
        if parsed.kind in {"radius", "diameter"}:
            # 圆通常是“被标注对象”而不是尺寸散件自身；径向标注只需文字、径向线
            # 和箭头。角度标注的 ARC 则必须保留。
            selected = [entity for entity in selected if entity_type(entity) != "CIRCLE"]
        return selected

    def _detect_exploded(self) -> List[DimensionResult]:
# 散件是最易误判的来源，采用“文字种子 -> 干扰门禁 -> 几何聚类 -> 点位恢复 ->
# 多证据评分 -> 挂靠判断”的顺序。任何一步证据不足都宁可跳过，不臆造结果。
# 只从 TEXT/MTEXT/ATTRIB/ATTDEF 起种，普通线段本身不会生成尺寸候选。
# consumed_text_handles 防止同一数据库文字在异常迭代器中被重复处理。
        results = []
        consumed_text_handles: Set[str] = set()
        for text_entity in self._entities:
            if entity_type(text_entity) not in TEXT_TYPES or is_interference_entity(text_entity):
                continue
            text_handle = entity_handle(text_entity)
            if text_handle and text_handle in consumed_text_handles:
                continue
            parsed = parse_dimension_text(entity_text(text_entity))
            if not parsed.is_dimension:
                continue
            scale_hint = text_height(text_entity)
            # 尺寸值本身为聚类半径提供上限尺度，才能覆盖文字高度很小但跨度很大的
            # 线性尺寸；cluster_radius_factor 仍是主要可调参数。
            radius = max(
                scale_hint * self.options.cluster_radius_factor,
                self.options.association_tolerance * 3.0,
                abs(parsed.value or 0.0) * 1.15,
            )
            if self._near_interference(text_entity, min(radius, scale_hint * 5.0)):
                continue
# 聚类半径的三项各有独立意义：文字尺度覆盖箭头与短界线，挂靠容差保证
# 极小字体仍有可搜索邻域，名义尺寸覆盖跨度远大于字高的线性尺寸。
# 干扰检查使用受限半径，而图元聚类使用完整半径，避免大尺寸跨越中心线时误杀。
            graphics = self._loose_graphics(text_entity, parsed, radius)
            if not graphics:
                continue
            circular_context = self._has_circular_context(text_entity, radius)
            if not _has_graphical_dimension_structure(
                parsed,
                graphics,
                scale_hint,
                circular_context,
                text_entity,
            ):
                continue
            kind = parsed.kind
            rough_points = _graphical_measurement_points(
                kind,
                graphics,
                parsed.value,
                scale_hint,
            )
            components = _graphical_components(
                kind,
                graphics,
                parsed.value,
                rough_points,
                scale_hint,
                text_entity,
            )
            if not components:
                continue
            # 宽松邻域只用于发现结构；重构源集合必须重新分割到实际参与
            # 尺寸线/界线/箭头的最小构件，附近零件线绝不能进入 source_handles。
            points = _graphical_measurement_points(
                kind,
                components,
                parsed.value,
                scale_hint,
            )
            confidence = _candidate_confidence(
                parsed,
                kind,
                components,
                points,
                False,
                scale_hint,
            )
# cluster 保存文字和精确选择的图形源；其 WCS bbox 是建块前后的视觉校验基准。
# handle 集决定事务删除范围，未参与结构的邻近零件几何不会被误删或改层。
            cluster = [text_entity] + components
            handles = _deduplicated_handles(cluster)
            result = DimensionResult(
                source_handles=handles,
                source_entity_type="EXPLODED",
                source_type="exploded",
                kind=kind,
                bbox=entities_bbox(cluster),
                measurement_points=points,
                value=parsed.value,
                tolerance=parsed.tolerance,
                is_orphan=True,
                confidence=confidence,
                text=parsed.normalized,
                source_is_insert=False,
                metadata={
                    "cluster_radius": radius,
                    "target_layer": self.options.target_layer,
                    "output_layer": self.options.target_layer,
                    "point_roles": _point_roles(kind, len(points)),
                },
            )
            result.is_orphan, association = self._is_orphan(result, set(handles))
            result.metadata["association"] = association
            self.candidate_count += 1
            results.append(result)
            if text_handle:
                consumed_text_handles.add(text_handle)
        return results

    def _critical_points(self, result: DimensionResult) -> List[Point3D]:
# 不同尺寸类型的“必须贴着零件”点位数量不同：
# - linear/diameter：两个被测端点都应关联；
# - radius：只要求圆周点关联，圆心位于孔内部是正常情况；
# - angular：两条射线点关联，理论顶点未必落在有限线段上；
# - ordinate：只要求特征端点关联，文字/引线端不属于被测零件。
# 这种语义化选择比对所有恢复点一刀切更能区分真正游离与合法标注。
        points = result.measurement_points
        if result.kind == "radius":
            return points[1:2]  # 圆心通常不在轮廓上，只验证圆周测量点。
        if result.kind == "angular" and len(points) >= 3:
            return points[1:3]
        if result.kind == "ordinate" and len(points) >= 2:
            return points[-1:]
        return points[:2]

# 挂靠拓扑不是“点碰到任意图元”这么简单。若只使用通用最近距离：
#
# - radius 的圆周点可能恰好被一条无关直线穿过，从而误判已挂靠；
# - diameter 两端可能分别落在两个无关圆上；
# - angular 两个射线点可能都由同一条交叉线证明；
# - linear 在较大容差下可能由同一条短线同时命中两端；
# - ordinate 则确实允许特征点落在线、圆、曲线或独立 POINT 上。
#
# 因此这里按五类施加不同的拓扑约束：
#
# - radius：参考必须为 CIRCLE/ARC，且中心、几何半径、圆周点同时一致；
# - diameter：同一个中心/半径一致的 CIRCLE/ARC 必须共同证明两端；
# - angular：两射线分别匹配方向误差不超过 15° 的不同参考线段；
# - linear：优先不同参考边；同一边只有平行且跨度覆盖两点时才可共同证明；
# - ordinate：仅检查最终特征点到任意合法参考几何的距离。
#
# “几何量”和“显示量”必须分开：DIMLFAC=2 可把真实 r10 显示为 20，显式文字
# 也可覆盖为 12.5，但圆心/半径拓扑仍必须使用 raw_measurement=10。显示业务值
# 用于报告，原始几何量用于关联，二者同时写 metadata 才可完整审计。
#
# INSERT 内部零件几何通过 virtual_entities() 转为 WCS 后进入 reference 索引。
# 每个虚拟子实体同时记录外层 INSERT handle：检测该块自身时排除全部子几何，
# 而另一个引用同一块定义的实例仍可独立承担挂靠。不能只比较块定义子 handle，
# 因为多个 INSERT 会共享这些 handle，却位于不同 WCS 位置。
#
# 目标层名称不是实体身份。用户可能预先在 Dim_Reconstruct_Layer 放置真实零件，
# 所以 reference 只排除块名以 DIM_RECON_ 开头的本系统产物及候选自身，不整层排除。
# 这也构成幂等边界：第二次运行跳过 DIM_RECON_* INSERT，既不重新检测，也不把
# 它的虚拟尺寸线当成零件参考，块数量不会随着重复处理持续增长。
#
# association metadata 始终保留 matched、required、nearest_distances、tolerance、
# constraint 与 reason。即使严格拓扑失败，最近距离仍帮助验收人员区分“距离超差”
# 和“实体类型/中心/方向不符”，而非只得到一个不可解释的布尔值。
#
    def _available_references(self, excluded_handles: Set[str]) -> List[Any]:
        """返回未被候选自身占用的参考几何。"""

        return [
            entity
            for entity in self._references
            if entity_handle(entity) not in excluded_handles
            and self._reference_owner_handles.get(id(entity), "")
            not in excluded_handles
        ]

    def _radial_association(
        self,
        result: DimensionResult,
        critical: Sequence[Point3D],
        references: Sequence[Any],
    ) -> Tuple[bool, Dict[str, Any]]:
        """以圆心、半径和圆周点共同验证半径/直径挂靠。"""

        # 挂靠是几何拓扑，必须使用 DIMLFAC/显式文字覆盖之前的原始测量量；
        # reported value 可以是 20，而真实被测圆仍是 r10。图形候选没有该
        # metadata 时才回退到其业务 value 或点位距离。
        geometry_measurement = _safe_float(result.metadata.get("raw_measurement"))
        if result.kind == "radius" and len(result.measurement_points) >= 2:
            centre = result.measurement_points[0]
            expected_radius = abs(
                geometry_measurement
                if geometry_measurement is not None
                else result.value
                if result.value is not None
                else distance_2d(*result.measurement_points[:2])
            )
        elif result.kind == "diameter" and len(result.measurement_points) >= 2:
            centre = midpoint(
                result.measurement_points[0],
                result.measurement_points[1],
            )
            expected_radius = abs(
                geometry_measurement * 0.5
                if geometry_measurement is not None
                else result.value * 0.5
                if result.value is not None
                else distance_2d(*result.measurement_points[:2]) * 0.5
            )
        else:
            return True, {
                "matched": 0,
                "required": max(1, len(critical)),
                "nearest_distances": [],
                "tolerance": self.options.association_tolerance,
                "constraint": "circle_center_radius_and_perimeter",
                "reason": "invalid_radial_measurement_points",
            }

        tolerance = self.options.association_tolerance
        numeric_tolerance = max(tolerance, expected_radius * 1.0e-7, 1.0e-7)
        candidate_distances = []
        for entity in references:
            if entity_type(entity) not in {"CIRCLE", "ARC"}:
                continue
            reference_centre = as_point3(safe_dxf_attr(entity, "center"))
            reference_radius = _safe_float(safe_dxf_attr(entity, "radius", None))
            if reference_radius is None:
                continue
            centre_error = distance_2d(centre, reference_centre)
            radius_error = abs(abs(reference_radius) - expected_radius)
            if centre_error > numeric_tolerance or radius_error > numeric_tolerance:
                continue
            distances = [
                max(
                    point_entity_distance(point, entity),
                    centre_error,
                    radius_error,
                )
                for point in critical
            ]
            candidate_distances.append(distances)

        nearest = [
            min((item[index] for item in candidate_distances), default=math.inf)
            for index in range(len(critical))
        ]
        # 直径两端必须由同一个中心/半径一致的圆或弧共同证明，不能各匹配无关圆。
        matched = max(
            (
                sum(distance <= numeric_tolerance for distance in distances)
                for distances in candidate_distances
            ),
            default=0,
        )
        required = len(critical)
        orphan = matched < required
        return orphan, {
            "matched": matched,
            "required": required,
            "nearest_distances": [
                None if not math.isfinite(distance) else distance for distance in nearest
            ],
            "tolerance": tolerance,
            "constraint": "circle_center_radius_and_perimeter",
            "reason": "radial_geometry_mismatch" if orphan else "all_points_associated",
        }

    def _angular_association(
        self,
        result: DimensionResult,
        critical: Sequence[Point3D],
        references: Sequence[Any],
    ) -> Tuple[bool, Dict[str, Any]]:
        """要求两条角度射线分别命中不同且方向一致的参考线段。"""

        tolerance = self.options.association_tolerance
        if len(result.measurement_points) < 3 or len(critical) < 2:
            return True, {
                "matched": 0,
                "required": 2,
                "nearest_distances": [],
                "tolerance": tolerance,
                "constraint": "two_distinct_aligned_rays",
                "reason": "invalid_angular_measurement_points",
            }
        vertex = result.measurement_points[0]
        match_sets: List[Set[Tuple[int, int]]] = []
        nearest_distances = []
        for ray_index, point in enumerate(critical):
            ray_point = result.measurement_points[ray_index + 1]
            ray_vector = (
                ray_point[0] - vertex[0],
                ray_point[1] - vertex[1],
                0.0,
            )
            matches: Set[Tuple[int, int]] = set()
            nearest = math.inf
            for entity in references:
                if entity_type(entity) not in {"LINE", "LWPOLYLINE", "POLYLINE"}:
                    continue
                for segment_index, segment in enumerate(entity_segments(entity)):
                    segment_vector = (
                        segment[1][0] - segment[0][0],
                        segment[1][1] - segment[0][1],
                        0.0,
                    )
                    alignment = angle_between(ray_vector, segment_vector)
                    alignment = min(alignment, 180.0 - alignment)
                    if alignment > 15.0:
                        continue
                    distance_value = point_segment_distance(point, *segment)
                    nearest = min(nearest, distance_value)
                    if distance_value <= tolerance:
                        matches.add((id(entity), segment_index))
            match_sets.append(matches)
            nearest_distances.append(
                None if not math.isfinite(nearest) else nearest
            )
        distinct_pair = any(
            first != second
            for first in match_sets[0]
            for second in match_sets[1]
        )
        matched = 2 if distinct_pair else int(bool(match_sets[0] or match_sets[1]))
        return not distinct_pair, {
            "matched": matched,
            "required": 2,
            "nearest_distances": nearest_distances,
            "tolerance": tolerance,
            "constraint": "two_distinct_aligned_rays",
            "reason": "angular_rays_not_distinct" if not distinct_pair else "all_points_associated",
        }

    def _linear_association(
        self,
        critical: Sequence[Point3D],
        references: Sequence[Any],
    ) -> Tuple[bool, Dict[str, Any]]:
        """验证线性两端，并限制单一参考线同时证明两端的条件。"""

        tolerance = self.options.association_tolerance
        matches: List[Dict[Tuple[Any, ...], Tuple[float, Optional[Segment]]]] = []
        nearest_distances = []
        for point in critical:
            point_matches: Dict[Tuple[Any, ...], Tuple[float, Optional[Segment]]] = {}
            nearest = math.inf
            for entity in references:
                kind = entity_type(entity)
                if kind in {"LINE", "LWPOLYLINE", "POLYLINE"}:
                    for segment_index, segment in enumerate(entity_segments(entity)):
                        distance_value = point_segment_distance(point, *segment)
                        nearest = min(nearest, distance_value)
                        if distance_value <= tolerance:
                            point_matches[(id(entity), segment_index)] = (
                                distance_value,
                                segment,
                            )
                elif kind in {"CIRCLE", "ARC", "ELLIPSE", "SPLINE"}:
                    distance_value = point_entity_distance(point, entity)
                    nearest = min(nearest, distance_value)
                    if distance_value <= tolerance:
                        point_matches[(id(entity), "curve")] = (distance_value, None)
            matches.append(point_matches)
            nearest_distances.append(
                None if not math.isfinite(nearest) else nearest
            )

        attached = False
        if len(matches) >= 2:
            attached = any(first != second for first in matches[0] for second in matches[1])
            if not attached and len(critical) >= 2:
                # 同一条连续零件边可以合法承载两端，但必须与测量方向近似平行，
                # 且自身跨度足以覆盖两点；短交叉线不能凭较大容差同时作证。
                measurement_vector = (
                    critical[1][0] - critical[0][0],
                    critical[1][1] - critical[0][1],
                    0.0,
                )
                for key in set(matches[0]).intersection(matches[1]):
                    segment = matches[0][key][1]
                    if segment is None:
                        attached = True
                        break
                    segment_vector = (
                        segment[1][0] - segment[0][0],
                        segment[1][1] - segment[0][1],
                        0.0,
                    )
                    alignment = angle_between(measurement_vector, segment_vector)
                    alignment = min(alignment, 180.0 - alignment)
                    if (
                        alignment <= 15.0
                        and _segment_length(segment) + tolerance * 2.0
                        >= distance_2d(critical[0], critical[1])
                    ):
                        attached = True
                        break
        matched = len(critical) if attached else sum(bool(item) for item in matches)
        if not attached:
            matched = min(matched, max(0, len(critical) - 1))
        return not attached, {
            "matched": matched,
            "required": len(critical),
            "nearest_distances": nearest_distances,
            "tolerance": tolerance,
            "constraint": "two_endpoints_with_distinct_or_spanning_geometry",
            "reason": "linear_endpoint_topology_mismatch" if not attached else "all_points_associated",
        }

    def _is_orphan(
        self,
        result: DimensionResult,
        excluded_handles: Set[str],
    ) -> Tuple[bool, Dict[str, Any]]:
# “未挂靠”定义为：至少一个该类型必需的测量关键点，在给定 WCS 容差内
# 找不到任何非尺寸参考几何。它衡量点位拓扑关系，不以文字是否靠近零件代替。
# excluded_handles 排除候选自身，尤其避免爆炸尺寸线或 INSERT 自己成为最近几何。
# 对每个关键点取所有参考实体中的最小几何距离；所有关键点均命中才算挂靠。
# 坐标标注额外检查由 horizontal_direction 反算的合法候选点，兼容不同写出器。
# 最近距离逐点写入 metadata，即使为无穷也序列化为 None，便于人工审核。
# association_tolerance 是图纸单位下的可配置容差，不与文字高度或聚类半径混用。
        critical = self._critical_points(result)
        if not critical:
            return True, {"matched": 0, "required": 1, "reason": "no_measurement_points"}
        references = self._available_references(excluded_handles)
        if result.kind in {"radius", "diameter"}:
            return self._radial_association(result, critical, references)
        if result.kind == "angular":
            return self._angular_association(result, critical, references)
        if result.kind == "linear":
            return self._linear_association(critical, references)
        matched = 0
        nearest_distances = []
        for point in critical:
            point_variants = [point]
            if result.kind == "ordinate":
                point_variants.extend(
                    as_point3(item)
                    for item in result.metadata.get("association_alternate_points", [])
                )
            distances = [
                point_entity_distance(candidate_point, entity)
                for candidate_point in point_variants
                for entity in references
            ]
            nearest = min(distances, default=math.inf)
            nearest_distances.append(None if not math.isfinite(nearest) else nearest)
            if nearest <= self.options.association_tolerance:
                matched += 1
# required 不是固定为 1：线性尺寸只有一端贴合、另一端断开时必须仍判为游离。
        required = len(critical)
        orphan = matched < required
        return orphan, {
            "matched": matched,
            "required": required,
            "nearest_distances": nearest_distances,
            "tolerance": self.options.association_tolerance,
            "reason": "measurement_point_not_on_geometry" if orphan else "all_points_associated",
        }

    @staticmethod
    def _deduplicate(results: Sequence[DimensionResult]) -> List[DimensionResult]:
        """按来源 handle 去重；重叠时保留置信度更高的结果。"""

# 先按置信度降序，意味着检测路径重叠时自然保留原生/证据更完整的候选。
# same_source 处理同一 handle 被多路径枚举；same_visual 处理虚拟实体没有稳定
# handle、但类型/文字/bbox 中心完全一致的情况。
# 视觉去重阈值只吸收浮点变换噪声，不会合并相邻且文本相同的批量尺寸。
# bbox 仅用于去重位置，不参与挂靠语义，后者始终由 measurement_points 决定。
        kept: List[DimensionResult] = []
        for result in sorted(results, key=lambda item: item.confidence, reverse=True):
            handles = set(result.source_handles)
            centre = bbox_center(result.bbox)
            duplicate = False
            for existing in kept:
                existing_handles = set(existing.source_handles)
                same_source = bool(handles and existing_handles and handles == existing_handles)
                same_visual = (
                    result.kind == existing.kind
                    and result.text == existing.text
                    and distance_2d(centre, bbox_center(existing.bbox)) <= 1.0e-5
                )
                if same_source or same_visual:
                    duplicate = True
                    break
            if not duplicate:
                kept.append(result)
        return kept


def detect_dimensions(
    doc: Any,
    options: Optional[ProcessingOptions] = None,
) -> List[DimensionResult]:
    """函数式便捷入口。"""

# 对外保留无状态函数入口，方便 CLI/API 调用和第三方集成；
# 统计信息需要由管线直接持有 DimensionDetector 实例读取。
    return DimensionDetector(doc, options).detect()


__all__ = ["DimensionDetector", "NATIVE_DIMENSION_KIND", "detect_dimensions"]
