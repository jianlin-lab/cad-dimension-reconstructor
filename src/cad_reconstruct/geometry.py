"""轻量 CAD 几何工具。

所有公开函数返回普通 tuple/list，不把 ezdxf 的 Vec3、BoundingBox 类型泄漏到
上层，因此审计 JSON 与单元测试不依赖具体 ezdxf 版本。本模块只在可用时惰性
调用 ezdxf 的高精度 bbox，实现仍能被没有安装 ezdxf 的环境导入。
"""

from dataclasses import dataclass
import math
from typing import Any, Iterable, Iterator, List, Optional, Sequence, Tuple

from .models import BoundingBox, Point3D


# 几何层的坐标与容差约定：
#
# - 输入实体可以来自模型空间，也可以是 ezdxf 展开 INSERT/DIMENSION 后的虚拟实体。
# - 对外坐标一律规范成 (x, y, z) 浮点 tuple，包围盒一律为 WCS 轴对齐二维范围。
# - 当前任务处理机械二维图，距离和相交判定使用 XY；Z 仍保留在点模型中供审计。
# - EPSILON 只处理浮点退化，不代表业务挂靠容差；后者由 ProcessingOptions 提供。
# - 精确 bbox 优先交给 ezdxf；手工算法是损坏实体、测试桩和无依赖环境的回退。
# - 单个坏实体不能中止全图识别，安全读取和虚拟展开都采用局部失败、局部降级。
EPSILON = 1.0e-9
Segment = Tuple[Point3D, Point3D]


def safe_dxf_attr(entity: Any, name: str, default: Any = None) -> Any:
    """兼容真实 ezdxf 实体和测试桩的安全属性读取。"""

# ezdxf 的 DXFNamespace 通常支持属性访问，不同版本/测试桩也可能只实现 get()。
# 两条路径都失败时返回调用方提供的默认值，避免 AttributeError 穿透识别循环。
# 这里不吞掉任意 Exception，编程错误仍应暴露；只容忍实体数据和接口形态异常。
# 返回值不在此处强制转换，让点、数值、字符串各自的规范化函数承担类型语义。
    namespace = getattr(entity, "dxf", None)
    if namespace is None:
        return default
    try:
        return getattr(namespace, name)
    except (AttributeError, TypeError, ValueError):
        pass
    getter = getattr(namespace, "get", None)
    if callable(getter):
        try:
            return getter(name, default)
        except (AttributeError, TypeError, ValueError):
            return default
    return default


# 实体类型统一转大写，屏蔽 ezdxf 实体、轻量测试桩与第三方适配器的命名差异。
# dxftype() 是权威来源；没有该 API 时才退化到 type 属性或类名。
def entity_type(entity: Any) -> str:
    method = getattr(entity, "dxftype", None)
    if callable(method):
        try:
            return str(method()).upper()
        except (AttributeError, TypeError, ValueError):
            pass
    return str(getattr(entity, "type", entity.__class__.__name__)).upper()


# handle 是 DXF 数据库内的实体身份。虚拟实体常无 handle，此时返回空串，
# 调用方必须把它当作只读几何而不是可直接删除的模型空间对象。
def entity_handle(entity: Any) -> str:
    value = safe_dxf_attr(entity, "handle", "")
    return "" if value is None else str(value)


# 缺失 layer 的实体按 DXF 默认层 0 处理；空字符串也归一为 0。
# 图层比较由上游使用 casefold，避免这里改变交付文件中的原始层名。
def entity_layer(entity: Any) -> str:
    value = safe_dxf_attr(entity, "layer", "0")
    return str(value or "0")


def as_point3(value: Any, default: Point3D = (0.0, 0.0, 0.0)) -> Point3D:
    """把 Vec2/Vec3、tuple 或具有 x/y/z 属性的对象转为三维点。"""

# 优先读取 x/y/z 属性以兼容 ezdxf Vec2/Vec3，再尝试序列协议以兼容 tuple/list。
# 二维值补 z=0；无法转换时返回显式默认点，保证 JSON 模型形状恒定。
# 此函数只做表示转换，不实施 OCS/UCS 到 WCS 的变换；调用者必须传入已在 WCS
# 的定义点或 virtual_entities() 产物，避免重复变换。
    if value is None:
        return default
    try:
        x = float(value.x)
        y = float(value.y)
        z = float(getattr(value, "z", 0.0))
        return x, y, z
    except (AttributeError, TypeError, ValueError):
        pass
    try:
        size = len(value)
        if size >= 2:
            return (
                float(value[0]),
                float(value[1]),
                float(value[2]) if size >= 3 else 0.0,
            )
    except (IndexError, KeyError, TypeError, ValueError):
        pass
    return default


# 下列向量原语故意保持无依赖和无对象分配约束，供 bbox、相交和距离热路径复用。
# 三维 add/subtract/scale/dot 保留 Z；cross_z 则明确计算 XY 平面的有向叉积。
def add(a: Point3D, b: Point3D) -> Point3D:
    return a[0] + b[0], a[1] + b[1], a[2] + b[2]


def subtract(a: Point3D, b: Point3D) -> Point3D:
    return a[0] - b[0], a[1] - b[1], a[2] - b[2]


def scale(vector: Point3D, factor: float) -> Point3D:
    return vector[0] * factor, vector[1] * factor, vector[2] * factor


def dot(a: Point3D, b: Point3D) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def cross_z(a: Point3D, b: Point3D) -> float:
    return a[0] * b[1] - a[1] * b[0]


def length(vector: Point3D) -> float:
# length/distance 用完整三维值，主要服务通用点几何；尺寸恢复另用 distance_2d。
    return math.sqrt(dot(vector, vector))


def distance(a: Point3D, b: Point3D) -> float:
    return length(subtract(a, b))


def distance_2d(a: Point3D, b: Point3D) -> float:
# 机械 CAD 的尺寸位于绘图平面，挂靠与长度匹配都以 WCS XY 投影为准。
    return math.hypot(a[0] - b[0], a[1] - b[1])


def midpoint(a: Point3D, b: Point3D) -> Point3D:
# 中点保留平均 Z，供损坏角度尺寸没有稳定交点时生成可审计回退点。
    return (a[0] + b[0]) * 0.5, (a[1] + b[1]) * 0.5, (a[2] + b[2]) * 0.5


def normalize(vector: Point3D) -> Point3D:
# 零向量没有方向；返回零向量而不是产生 NaN，防止污染后续 bbox 与 JSON。
    magnitude = length(vector)
    if magnitude <= EPSILON:
        return 0.0, 0.0, 0.0
    return scale(vector, 1.0 / magnitude)


def angle_between(a: Point3D, b: Point3D) -> float:
    """返回两向量的 0..180 度夹角。"""

# 点积结果受浮点舍入影响可能略超 [-1, 1]，acos 前必须夹紧。
# 任一向量退化时不存在可靠角度，返回 0 让检测器把该线对作为平行/无效证据排除。
    denominator = length(a) * length(b)
    if denominator <= EPSILON:
        return 0.0
    cosine = max(-1.0, min(1.0, dot(a, b) / denominator))
    return math.degrees(math.acos(cosine))


# 点到线段距离使用正交投影参数 t，并把 t 截断在 [0,1]。
# 这与点到无限直线不同：挂靠点超出有限零件边界时应计算到最近端点的距离。
# 退化线段按点处理，避免除以接近零的向量平方长度。
def point_segment_distance(point: Point3D, start: Point3D, end: Point3D) -> float:
    vector = subtract(end, start)
    denominator = dot(vector, vector)
    if denominator <= EPSILON:
        return distance(point, start)
    parameter = max(0.0, min(1.0, dot(subtract(point, start), vector) / denominator))
    projection = add(start, scale(vector, parameter))
    return distance(point, projection)


def segment_intersection(
    first: Segment,
    second: Segment,
    extend: bool = False,
) -> Optional[Point3D]:
    """求二维线段/直线交点，Z 取四端点均值。"""

# 采用二维参数方程 p+t*r=q+u*s。叉积为零表示平行或共线，无法唯一确定交点。
# extend=False 时同时限制 t/u 落在线段范围；角度尺寸恢复使用 extend=True，
# 因为两条被标注射线可能在实际有限线段之外才相交。
# Z 不参与相交判定，但返回四端点平均 Z，避免无条件压到零平面造成坐标丢失。
    p, p2 = first
    q, q2 = second
    r = subtract(p2, p)
    s = subtract(q2, q)
    denominator = cross_z(r, s)
    if abs(denominator) <= EPSILON:
        return None
    q_minus_p = subtract(q, p)
    t = cross_z(q_minus_p, s) / denominator
    u = cross_z(q_minus_p, r) / denominator
    if not extend and not (-EPSILON <= t <= 1.0 + EPSILON and -EPSILON <= u <= 1.0 + EPSILON):
        return None
    return p[0] + t * r[0], p[1] + t * r[1], sum(item[2] for item in (p, p2, q, q2)) / 4.0


@dataclass
class BBoxBuilder:
    """可增量累积的二维轴对齐世界坐标包围盒。"""

# 初值使用正负无穷，使第一次合法 include_point 无需特殊分支。
# 这里只累积 XY，因为验收输出定义为 WCS axis-aligned 2D bbox。
# 非有限坐标被忽略；若最终没有任何合法点，则 as_tuple 返回调用方指定的零盒。
    min_x: float = math.inf
    min_y: float = math.inf
    max_x: float = -math.inf
    max_y: float = -math.inf

    @property
    def valid(self) -> bool:
# min<=max 同时验证至少有一个点被纳入；空 builder 的 +inf/-inf 不满足条件。
        return self.min_x <= self.max_x and self.min_y <= self.max_y

    def include_point(self, point: Point3D) -> None:
# NaN 参与 min/max 会使结果依赖参数顺序，Infinity 又无法进入严格 JSON；均跳过。
        if not (math.isfinite(point[0]) and math.isfinite(point[1])):
            return
        self.min_x = min(self.min_x, point[0])
        self.min_y = min(self.min_y, point[1])
        self.max_x = max(self.max_x, point[0])
        self.max_y = max(self.max_y, point[1])

    def include_bbox(self, bbox: Optional[BoundingBox]) -> None:
# AABB 只需纳入左下和右上两角即可完成并集，无需展开四个角。
        if bbox is None:
            return
        self.include_point((bbox[0], bbox[1], 0.0))
        self.include_point((bbox[2], bbox[3], 0.0))

    def as_tuple(self, default: BoundingBox = (0.0, 0.0, 0.0, 0.0)) -> BoundingBox:
# tuple 输出切断内部可变状态，便于 dataclass 和 JSON 层安全复用。
        if not self.valid:
            return default
        return self.min_x, self.min_y, self.max_x, self.max_y


# bbox_center/diagonal 只用于视觉聚类、箭头尺度和去重，不替代真实测量点。
def bbox_center(bbox: BoundingBox) -> Point3D:
    return (bbox[0] + bbox[2]) * 0.5, (bbox[1] + bbox[3]) * 0.5, 0.0


def bbox_diagonal(bbox: BoundingBox) -> float:
    return math.hypot(bbox[2] - bbox[0], bbox[3] - bbox[1])


def bbox_distance(first: BoundingBox, second: BoundingBox) -> float:
# 两个 AABB 重叠时两个轴向间隙均为零；分离时取最近边的欧氏距离。
# 该距离对文字旋转和实体锚点不敏感，适合作为散件邻域聚类判据。
    dx = max(first[0] - second[2], second[0] - first[2], 0.0)
    dy = max(first[1] - second[3], second[1] - first[3], 0.0)
    return math.hypot(dx, dy)


def expand_bbox(bbox: BoundingBox, amount: float) -> BoundingBox:
# 负扩张没有明确业务含义，钳制为零以保持包围盒包含原对象的不变量。
    amount = max(0.0, float(amount))
    return bbox[0] - amount, bbox[1] - amount, bbox[2] + amount, bbox[3] + amount


def bbox_intersects(first: BoundingBox, second: BoundingBox, tolerance: float = 0.0) -> bool:
# “带容差相交”等价于两个 bbox 的最近距离不超过非负 tolerance。
    return bbox_distance(first, second) <= max(0.0, tolerance)


def _angle_in_arc(angle: float, start: float, end: float) -> bool:
# DXF 圆弧允许跨越 0°，例如 start=350、end=10。把 end 和待测角按需加 360，
# 可在单调区间内判断，而不依赖具体角度的正负或大于 360 的写出形式。
# EPSILON 容许端点上的浮点舍入，保证弧端点总被视为弧的一部分。
    angle %= 360.0
    start %= 360.0
    end %= 360.0
    if end < start:
        end += 360.0
    if angle < start:
        angle += 360.0
    return start - EPSILON <= angle <= end + EPSILON


# AABB 的极值不一定只在弧的起止点；弧经过的 0/90/180/270° 也必须纳入。
# 这五至六个解析点足以精确给出任意圆弧的轴对齐 XY 包围盒，无需密集采样。
# 中心和半径来自实体定义，返回点自然继承中心 Z。
def _arc_points(entity: Any) -> List[Point3D]:
    centre = as_point3(safe_dxf_attr(entity, "center"))
    radius = abs(float(safe_dxf_attr(entity, "radius", 0.0) or 0.0))
    start = float(safe_dxf_attr(entity, "start_angle", 0.0) or 0.0)
    end = float(safe_dxf_attr(entity, "end_angle", 360.0) or 360.0)
    angles = [start, end]
    angles.extend(value for value in (0.0, 90.0, 180.0, 270.0) if _angle_in_arc(value, start, end))
    return [
        (
            centre[0] + radius * math.cos(math.radians(angle)),
            centre[1] + radius * math.sin(math.radians(angle)),
            centre[2],
        )
        for angle in angles
    ]


# 折线读取兼容 LWPOLYLINE.get_points("xy")、无格式参数的测试桩，以及旧式
# POLYLINE 的 vertices 属性/方法。输出仅保留顶点；bulge 弧段的精确 bbox
# 在 ezdxf 快速路径中计算，手工路径作为依赖不可用时的保守回退。
# 任一版本形态失败就尝试下一种，不让一个不兼容 getter 中断整图。
def _polyline_points(entity: Any) -> List[Point3D]:
    kind = entity_type(entity)
    if kind == "LWPOLYLINE":
        getter = getattr(entity, "get_points", None)
        if callable(getter):
            try:
                return [as_point3(item) for item in getter("xy")]
            except (AttributeError, TypeError, ValueError):
                try:
                    return [as_point3(item) for item in getter()]
                except (AttributeError, TypeError, ValueError):
                    return []
    vertices = getattr(entity, "vertices", [])
    try:
        values = vertices() if callable(vertices) else vertices
        return [as_point3(safe_dxf_attr(item, "location", item)) for item in values]
    except (AttributeError, TypeError, ValueError):
        return []


# ezdxf bbox 不可用时，用文字锚点、估算宽高和旋转构造 WCS 四角。
# TEXT 宽度按字符数×字高×0.62 估算；MTEXT 多行高度按 1.25 行距估算。
# width/width_factor 的来源在不同文字类型中含义略异，因此这是用于聚类的近似盒，
# 不作为测量点或最终几何精度的依据。
# 旋转采用局部 x/y 单位向量，把四角显式转换到世界坐标后再生成 AABB。
def _text_corners(entity: Any) -> List[Point3D]:
    anchor = text_anchor(entity)
    height = text_height(entity)
    content = entity_text(entity)
    lines = content.splitlines() or [content]
    width_factor = float(safe_dxf_attr(entity, "width", 0.0) or 0.0)
    if width_factor <= EPSILON:
        width_factor = float(safe_dxf_attr(entity, "width_factor", 1.0) or 1.0)
        width_factor *= max((len(line) for line in lines), default=1) * height * 0.62
    text_box_height = max(1, len(lines)) * height * 1.25
    rotation = math.radians(float(safe_dxf_attr(entity, "rotation", 0.0) or 0.0))
    unit_x = (math.cos(rotation), math.sin(rotation), 0.0)
    unit_y = (-math.sin(rotation), math.cos(rotation), 0.0)
    return [
        add(anchor, add(scale(unit_x, x), scale(unit_y, y)))
        for x, y in ((0.0, 0.0), (width_factor, 0.0), (width_factor, text_box_height), (0.0, text_box_height))
    ]


# MTEXT 优先使用 plain_text()，让上层解析器收到去掉部分布局控制的可读内容；
# 若该 API 不可用，再读取通用 dxf.text/text 属性。完整控制码清理由 textparse 负责。
# 这里永远返回字符串，避免 None 或代理对象泄漏进正则表达式。
def entity_text(entity: Any) -> str:
    kind = entity_type(entity)
    if kind == "MTEXT":
        plain = getattr(entity, "plain_text", None)
        if callable(plain):
            try:
                return str(plain())
            except (AttributeError, TypeError, ValueError):
                pass
    value = safe_dxf_attr(entity, "text", None)
    if value is None:
        value = getattr(entity, "text", "")
    return str(value or "")


# 文字对齐方式不同会把有效位置保存在 insert、align_point 或 location。
# 按这个优先级寻找可用锚点；失败时返回 WCS 原点，仅作为 bbox 回退。
def text_anchor(entity: Any) -> Point3D:
    for attribute in ("insert", "align_point", "location"):
        value = safe_dxf_attr(entity, attribute, None)
        if value is not None:
            return as_point3(value)
    return 0.0, 0.0, 0.0


# TEXT 使用 height，MTEXT 常用 char_height；两者都规范成正数。
# 1e-3 下限防止零字高把聚类半径和箭头阈值压为零，但不影响 CAD 实体本身。
def text_height(entity: Any) -> float:
    value = safe_dxf_attr(entity, "height", None)
    if value is None:
        value = safe_dxf_attr(entity, "char_height", 1.0)
    try:
        return max(abs(float(value)), 1.0e-3)
    except (TypeError, ValueError):
        return 1.0


# 手工点提取是高精度 ezdxf bbox 的降级通道，同时服务 SPLINE/ELLIPSE 距离近似。
# 每种实体只提取足以覆盖或采样其几何范围的 WCS 点，不构造新的 CAD 对象。
# LINE 取两端；文字取旋转矩形四角；CIRCLE 取四个轴向极点；ARC 取解析极点。
# 折线保留顶点，面实体保留四顶点，POINT 保留 location。
# ELLIPSE 沿参数区间取 33 个点，兼顾速度和损坏/无依赖场景下的范围精度。
# SPLINE/HELIX 优先 fit_points，再退到 control_points；这只是折线近似而非精确曲线。
# 未知类型最后尝试 location/insert/center，以便至少产生可审计的退化 bbox。
def _manual_entity_points(entity: Any) -> List[Point3D]:
    kind = entity_type(entity)
    if kind == "LINE":
        return [as_point3(safe_dxf_attr(entity, "start")), as_point3(safe_dxf_attr(entity, "end"))]
    if kind in {"TEXT", "MTEXT", "ATTRIB", "ATTDEF"}:
        return _text_corners(entity)
    if kind in {"CIRCLE", "ARC"}:
        centre = as_point3(safe_dxf_attr(entity, "center"))
        radius = abs(float(safe_dxf_attr(entity, "radius", 0.0) or 0.0))
        if kind == "CIRCLE":
            return [
                (centre[0] - radius, centre[1], centre[2]),
                (centre[0] + radius, centre[1], centre[2]),
                (centre[0], centre[1] - radius, centre[2]),
                (centre[0], centre[1] + radius, centre[2]),
            ]
        return _arc_points(entity)
    if kind in {"LWPOLYLINE", "POLYLINE"}:
        return _polyline_points(entity)
    if kind in {"SOLID", "TRACE", "3DFACE"}:
        return [as_point3(safe_dxf_attr(entity, "vtx%d" % index)) for index in range(4)]
    if kind == "POINT":
        return [as_point3(safe_dxf_attr(entity, "location"))]
    if kind == "ELLIPSE":
# major_axis 是中心到主轴端点的向量；minor 由二维正交旋转并乘 ratio 得到。
# 参数可能跨周期，end<start 时加 2π 后均匀采样整个实际区间。
        centre = as_point3(safe_dxf_attr(entity, "center"))
        major = as_point3(safe_dxf_attr(entity, "major_axis", (1.0, 0.0, 0.0)))
        ratio = abs(float(safe_dxf_attr(entity, "ratio", 1.0) or 1.0))
        minor = (-major[1] * ratio, major[0] * ratio, major[2] * ratio)
        start = float(safe_dxf_attr(entity, "start_param", 0.0) or 0.0)
        end = float(safe_dxf_attr(entity, "end_param", 2.0 * math.pi) or (2.0 * math.pi))
        if end < start:
            end += 2.0 * math.pi
        return [
            add(centre, add(scale(major, math.cos(start + (end - start) * i / 32.0)), scale(minor, math.sin(start + (end - start) * i / 32.0))))
            for i in range(33)
        ]
    if kind in {"SPLINE", "HELIX"}:
# 拟合点更接近可见曲线；只有缺失时才使用可能超出曲线的控制点。
        for attribute in ("fit_points", "control_points"):
            values = getattr(entity, attribute, None)
            if values:
                try:
                    return [as_point3(item) for item in values]
                except (TypeError, ValueError):
                    continue
    for attribute in ("location", "insert", "center"):
        value = safe_dxf_attr(entity, attribute, None)
        if value is not None:
            return [as_point3(value)]
    return []


def virtual_entities(entity: Any, max_depth: int = 8) -> Iterator[Any]:
    """安全展开 DIMENSION/INSERT；ezdxf 会负责块变换到 WCS。"""

# virtual_entities() 是局部块坐标到 WCS 的权威边界：插入、旋转、缩放均由
# ezdxf 应用。检测器绝不手工重复这些变换，从而避免嵌套块的坐标错位。
# 嵌套 INSERT 递归展开，但 max_depth=8 防止恶意/损坏循环块耗尽栈或无限遍历。
# 若嵌套块无法展开，仍 yield 当前 child；上层可从其插入点获得退化 bbox。
# 非均匀缩放、代理对象等实体级错误被限制在当前块，符合“损坏 CAD 友好报错”要求。
# 生成的是只读虚拟实体，其 handle 不能用于模型空间删除。
    if max_depth <= 0:
        return
    generator = getattr(entity, "virtual_entities", None)
    if not callable(generator):
        return
    try:
        for child in generator():
            if entity_type(child) == "INSERT" and max_depth > 1:
                nested = list(virtual_entities(child, max_depth - 1))
                if nested:
                    for item in nested:
                        yield item
                    continue
            yield child
    except Exception:
        # 非均匀缩放的块、损坏的代理实体等可能无法虚拟化；调用者会回退到
        # 插入点 bbox，单个坏块不应让整张图纸识别失败。
        return


def entity_bbox(entity: Any, use_ezdxf: bool = True) -> BoundingBox:
    """计算单个实体的 WCS 轴对齐包围盒。"""

# INSERT/DIMENSION 先展开虚拟子实体并做 bbox 并集，确保块局部坐标经过完整变换。
# 普通实体优先使用 ezdxf.bbox.extents，它能正确处理 bulge、样条和复杂文字。
# fast=True 牺牲的是极少量曲线细分精度，换取每图 <=1 秒目标所需的吞吐。
# ezdxf 缺失、实体损坏或 bbox API 失败时，切换到本模块的确定性手工点算法。
# 最终返回 (min_x,min_y,max_x,max_y)，不泄漏 ezdxf BoundingBox 类型。
    kind = entity_type(entity)
    if kind in {"INSERT", "DIMENSION"}:
        children = list(virtual_entities(entity))
        if children:
            return entities_bbox(children, use_ezdxf=use_ezdxf)

    if use_ezdxf:
        try:
            from ezdxf import bbox as ezdxf_bbox  # type: ignore

            box = ezdxf_bbox.extents([entity], fast=True)
            if getattr(box, "has_data", False):
                minimum = as_point3(box.extmin)
                maximum = as_point3(box.extmax)
                return minimum[0], minimum[1], maximum[0], maximum[1]
        except (ImportError, AttributeError, TypeError, ValueError, RuntimeError):
            pass

    builder = BBoxBuilder()
# 手工点已约定为 WCS；BBoxBuilder 会过滤非有限坐标并在空结果时给出零盒。
    for point in _manual_entity_points(entity):
        builder.include_point(point)
    return builder.as_tuple()


# 多实体 bbox 通过逐项调用 entity_bbox 实现统一容错；生成器输入只遍历一次。
# 该函数用于散件簇和虚拟块的整体视觉范围，不对实体顺序作任何假设。
def entities_bbox(entities: Iterable[Any], use_ezdxf: bool = True) -> BoundingBox:
    builder = BBoxBuilder()
    for entity in entities:
        builder.include_bbox(entity_bbox(entity, use_ezdxf=use_ezdxf))
    return builder.as_tuple()


def entity_segments(entity: Any) -> List[Segment]:
    """抽取尺寸重构所需的直线段。弧线仍由专门的圆弧逻辑处理。"""

# 统一线段表示让五类恢复算法无需关心 LINE、折线、箭头面或块引用差异。
# 折线按相邻顶点成段；closed 标志存在时补最后到第一点的闭合边。
# SOLID/TRACE/3DFACE 取边界环，可为爆炸箭头提供短线/闭合证据。
# INSERT/DIMENSION 递归使用 WCS 虚拟实体，保证块旋转缩放后的端点正确。
# ARC/CIRCLE 不在这里离散成弦，避免角度和半径恢复把曲线误当直线；
# 它们由 detector._circle_data 和 _arc_distance 使用解析几何处理。
    kind = entity_type(entity)
    if kind == "LINE":
        return [(as_point3(safe_dxf_attr(entity, "start")), as_point3(safe_dxf_attr(entity, "end")))]
    if kind in {"LWPOLYLINE", "POLYLINE"}:
        points = _polyline_points(entity)
        result = list(zip(points, points[1:]))
        closed = bool(getattr(entity, "closed", False) or safe_dxf_attr(entity, "flags", 0) & 1)
        if closed and len(points) > 2:
            result.append((points[-1], points[0]))
        return result
    if kind in {"SOLID", "TRACE", "3DFACE"}:
        points = _manual_entity_points(entity)
        return list(zip(points, points[1:] + points[:1])) if points else []
    if kind in {"INSERT", "DIMENSION"}:
        result = []
        for child in virtual_entities(entity):
            result.extend(entity_segments(child))
        return result
    return []


def farthest_pair(points: Sequence[Point3D]) -> Optional[Segment]:
# 当文字值缺失或图形无法识别出明确尺寸线时，最远点对提供候选簇的最大跨度。
# 这是保守回退，不代表一定是测量点；检测器会因缺少数值一致证据降低置信度。
# O(n²) 对每个局部候选簇的少量端点足够快，且比凸包依赖更易审计。
# 少于两个点时保持 None，让上层明确处理“无法恢复”，而不是返回零长度伪点对。
    best = None
    best_distance = -1.0
    for index, first in enumerate(points):
        for second in points[index + 1 :]:
            current = distance_2d(first, second)
            if current > best_distance:
                best = first, second
                best_distance = current
    return best


def closest_pair_to_distance(points: Sequence[Point3D], target: float) -> Optional[Segment]:
    """选择长度最接近目标值的点对，平局时优先更长的点对。"""

# 枚举候选端点对并以 (绝对长度误差, -实际长度) 作字典序评分。
# 第一项直接验证文字名义值，第二项在相同误差时抑制箭头内部的微小边。
# target 转绝对值，因为机械尺寸的长度语义非负；坐标标注不会调用该匹配。
# 零长度点对不提供可重构跨度，预先跳过。
    best = None
    best_key = (math.inf, math.inf)
    target = abs(float(target))
    for index, first in enumerate(points):
        for second in points[index + 1 :]:
            current = distance_2d(first, second)
            if current <= EPSILON:
                continue
            key = (abs(current - target), -current)
            if key < best_key:
                best = first, second
                best_key = key
    return best


# 顶点去重采用实际二维距离而非浮点 tuple 相等，可吸收 DXF 变换产生的微小抖动。
# 保留首次出现顺序，使后续点对选择和审计输出具有确定性。
# tolerance 仅用于同一候选簇拓扑去重，不应替代业务挂靠容差。
def unique_points(points: Iterable[Point3D], tolerance: float = 1.0e-6) -> List[Point3D]:
    result = []
    for point in points:
        if not any(distance_2d(point, existing) <= tolerance for existing in result):
            result.append(point)
    return result


# 点到圆的距离是“到圆周”而非到圆心；点到弧还必须验证极角是否落在弧段。
# 若垂足极角在弧内，径向差即最短距离；否则最短路径落在两个弧端点之一。
# 这一区别直接影响半径/直径标注是否真正挂靠有限圆弧。
def _arc_distance(point: Point3D, entity: Any) -> float:
    centre = as_point3(safe_dxf_attr(entity, "center"))
    radius = abs(float(safe_dxf_attr(entity, "radius", 0.0) or 0.0))
    radial = distance_2d(point, centre)
    if entity_type(entity) == "CIRCLE":
        return abs(radial - radius)
    angle = math.degrees(math.atan2(point[1] - centre[1], point[0] - centre[0])) % 360.0
    start = float(safe_dxf_attr(entity, "start_angle", 0.0) or 0.0)
    end = float(safe_dxf_attr(entity, "end_angle", 0.0) or 0.0)
    if _angle_in_arc(angle, start, end):
        return abs(radial - radius)
    endpoints = _arc_points(entity)[:2]
    return min((distance_2d(point, item) for item in endpoints), default=math.inf)


def point_entity_distance(point: Point3D, entity: Any) -> float:
    """测量点到可作为被标注几何的实体的近似距离。"""

# 挂靠判断依赖“点到可见几何边界”的最近距离，而不是 bbox 或实体锚点距离。
# 直线/折线/面边界取所有有限线段的最小距离；圆弧使用解析径向距离。
# POINT 直接用三维点距；机械二维测试通常 z=0，因此与二维结果一致。
# ELLIPSE/SPLINE/HELIX 使用手工采样点之间的折线近似，足以作为容差内关联证据。
# 文字、块和尺寸自身不是被标注参考几何，返回 Infinity 保证不会误匹配。
# 无可用段时也返回 Infinity，最终报告会序列化为 None 而非非法 JSON 数值。
    kind = entity_type(entity)
    if kind in {"LINE", "LWPOLYLINE", "POLYLINE", "SOLID", "TRACE", "3DFACE"}:
        return min(
            (point_segment_distance(point, start, end) for start, end in entity_segments(entity)),
            default=math.inf,
        )
    if kind in {"CIRCLE", "ARC"}:
        return _arc_distance(point, entity)
    if kind == "POINT":
        return distance(point, as_point3(safe_dxf_attr(entity, "location")))
    if kind in {"ELLIPSE", "SPLINE", "HELIX"}:
        points = _manual_entity_points(entity)
        return min(
            (point_segment_distance(point, first, second) for first, second in zip(points, points[1:])),
            default=math.inf,
        )
    return math.inf


# 中心线识别同时看实体类型、图层名和线型名，以适配原生 CENTERLINE/CENTERMARK、
# 传统 CAD 的 CENTER/CENTRE 命名，以及中文“中心”层。匹配统一转大写。
# 中心线属于定位辅助线，不应被尺寸关键点用作“已挂靠零件”的证据。
def is_centerline(entity: Any) -> bool:
    kind = entity_type(entity)
    if kind in {"CENTERLINE", "CENTERMARK"}:
        return True
    layer = entity_layer(entity).upper()
    linetype = str(safe_dxf_attr(entity, "linetype", "")).upper()
    return any(marker in layer or marker in linetype for marker in ("CENTER", "CENTRE", "中心"))


def is_interference_entity(entity: Any) -> bool:
    """任务书明确要求排除的引线、公差框与中心线。"""

# LEADER/MLEADER 是注释引线而非本任务五类尺寸；TOLERANCE 是形位公差框。
# 它们若进入散件簇，会让普通注释文字获得线段/箭头证据并造成假阳性。
# 中心线由语义名称判定后统一在此排除，使原生、块和散件路径共享门禁。
    if entity_type(entity) in {"LEADER", "MLEADER", "TOLERANCE"}:
        return True
    return is_centerline(entity)


# reference geometry 定义了哪些实体可以承载尺寸挂靠关系。
# 明确先排干扰项，再允许零件常见的线、折线、圆、弧、椭圆、样条和点。
# TEXT/INSERT/DIMENSION 不在集合中，防止标注文字或标注块彼此“挂靠”。
# SOLID/3DFACE 主要用作箭头图元，也不作为零件参考，以降低误命中。
def is_reference_geometry(entity: Any) -> bool:
    if is_interference_entity(entity):
        return False
    return entity_type(entity) in {
        "LINE",
        "LWPOLYLINE",
        "POLYLINE",
        "CIRCLE",
        "ARC",
        "ELLIPSE",
        "SPLINE",
        "POINT",
    }


__all__ = [
    "BBoxBuilder",
    "EPSILON",
    "Segment",
    "add",
    "angle_between",
    "as_point3",
    "bbox_center",
    "bbox_diagonal",
    "bbox_distance",
    "bbox_intersects",
    "closest_pair_to_distance",
    "distance",
    "distance_2d",
    "dot",
    "entities_bbox",
    "entity_bbox",
    "entity_handle",
    "entity_layer",
    "entity_segments",
    "entity_text",
    "entity_type",
    "expand_bbox",
    "farthest_pair",
    "is_centerline",
    "is_interference_entity",
    "is_reference_geometry",
    "length",
    "midpoint",
    "normalize",
    "point_entity_distance",
    "point_segment_distance",
    "safe_dxf_attr",
    "scale",
    "segment_intersection",
    "subtract",
    "text_anchor",
    "text_height",
    "unique_points",
    "virtual_entities",
]
