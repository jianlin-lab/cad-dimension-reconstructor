"""CAD 尺寸文字的清洗、数值和公差解析。

DXF 的 TEXT/MTEXT 内容往往混有 AutoCAD 控制码，例如 ``%%c``、``\\S``
堆叠文字以及字体/高度声明。识别器只依赖本模块的纯字符串函数，因此可以在
不安装 ezdxf 的环境里单独测试。
"""

from dataclasses import asdict, dataclass
import re
import unicodedata
from typing import Any, Dict, Optional, Tuple

from .models import Tolerance


# 文本层只回答“这段文字表达了什么”，不单独决定其是否属于真实尺寸。
# 周围图形证据、测量点恢复和挂靠关系由 detector 叠加，避免正则独断误识别。
# 业务类型严格限制为 linear、radius、diameter、angular、ordinate 五类。
# 清洗过程始终保留 raw 原文，并在 normalized 中给出可审计的统一表示。
# 小数逗号、全角符号、MTEXT 堆叠公差与 AutoCAD %% 控制码在此集中兼容。
# 数值模式不接受科学计数法，因为机械图中它更常见于说明文字而非尺寸标注。
#
# 典型规范化示例：
#
# - ``%%c20`` -> ``Ø20`` -> diameter, value=20；
# - ``R10\S+0.2^-0.1;`` -> ``R10+0.2/-0.1`` -> radius + asymmetric；
# - ``45%%d`` -> ``45°`` -> angular；
# - ``X=-12,5`` -> ordinate, value=-12.5；
# - ``10.20/9.80`` -> linear, value=10.0, limits(+0.2/-0.2)。
#
# 关键不变量：
#
# - value 是名义测量值，不把公差数字误选为 value；
# - ordinate 保留符号，其余四类转换为非负物理量；
# - tolerance.lower 始终为负偏差或零，upper 始终为正偏差或零；
# - 清洗未知格式码时宁可保留普通内容，也不创造原文中不存在的数字；
# - is_dimension=False 的结果仍完整返回，供调用者解释拒绝原因；
# - confidence 只用于候选排序，不能绕过散件结构证据门禁。
_NUMBER = r"[+-]?(?:\d+(?:[\.,]\d*)?|[\.,]\d+)"
_NUMBER_RE = re.compile(_NUMBER)


@dataclass
class ParsedDimensionText:
    """尺寸文本的解析结果。"""

    raw: str
    normalized: str
    kind: str = "unknown"
    value: Optional[float] = None
    tolerance: Optional[Tolerance] = None
    prefix: str = ""
    suffix: str = ""
    is_dimension: bool = False
    confidence: float = 0.0

    @property
    def kind_hint(self) -> str:
# 兼容旧调用方的字段名；返回的是最终规范化类型，而非未经验证的输入提示。
        return self.kind

    def to_dict(self) -> Dict[str, Any]:
# asdict 负责 dataclass 展开；Tolerance 显式走自身序列化约定，保持字段稳定。
        data = asdict(self)
        if self.tolerance is not None:
            data["tolerance"] = self.tolerance.to_dict()
        return data


# MTEXT 的 \U+XXXX/XXXXXXXX 表示 Unicode 码位。非法转义按空串降级，
# 使单个损坏控制码不会阻断同一文字中其余尺寸数值的解析。
def _decode_unicode_escape(match: "re.Match[str]") -> str:
    try:
        return chr(int(match.group(1), 16))
    except (TypeError, ValueError):
        return ""


def strip_mtext_formatting(text: Any) -> str:
    """移除常见 TEXT/MTEXT 控制码并保留可读的尺寸语义。

    本函数并非完整 MTEXT 解释器，但覆盖尺寸标注中常见的直径、角度、正负号、
    换行与上下公差。未知控制码会尽量被丢弃，而普通反斜线文本会保留。
    """

# NFKC 先统一全角数字、字母和兼容字符，再替换 AutoCAD 特有控制码。
# 直径、角度、正负号统一为 Ø、°、±，后续类型/公差正则无需维护多套别名。
# 顺序刻意先解码有语义的控制码，再删除字体、颜色等纯排版控制码。
# 本函数不修改 raw；调用方同时保存原文和 normalized，方便验收追溯。
    if text is None:
        return ""
    value = unicodedata.normalize("NFKC", str(text))
    value = re.sub(r"%%[cC]", "Ø", value)
    value = re.sub(r"%%[dD]", "°", value)
    value = re.sub(r"%%[pP]", "±", value)
    value = re.sub(r"\\U\+([0-9A-Fa-f]{4,8})", _decode_unicode_escape, value)

    # AutoCAD 的 \Supper^lower; 表示堆叠公差。转成普通斜杠后可统一解析。
    def replace_stack(match: "re.Match[str]") -> str:
# MTEXT 堆叠可用 ^ 或 # 分隔上下项；统一成 / 后复用后续公差解析。
# 这里不解释正负或名义值，使“格式解码”和“尺寸语义”保持两个阶段。
        content = match.group(1)
        return content.replace("^", "/").replace("#", "/")

    value = re.sub(r"\\S([^;]*);", replace_stack, value, flags=re.IGNORECASE)
# \P 是段落换行，\X 是列换行；对单个尺寸语义均可归一为空格。
    value = re.sub(r"\\[PX]", " ", value, flags=re.IGNORECASE)
    value = value.replace("\\~", " ")
    # 字体、高度、宽度、颜色、倾斜角等格式声明都以分号结束。
    value = re.sub(
        r"\\(?:A|C|F|H|Q|T|W)[^;]*;",
        "",
        value,
        flags=re.IGNORECASE,
    )
# 下划线、上划线、删除线等开关不改变尺寸数值，只删除控制符而保留内容。
    value = re.sub(r"\\[LlOoKk]", "", value)
# 花括号只控制局部分组；随后统一直径字形、数学减号和全角正号。
    value = value.replace("{", "").replace("}", "")
    value = value.replace("∅", "Ø").replace("⌀", "Ø").replace("φ", "Φ")
    value = value.replace("−", "-").replace("–", "-").replace("＋", "+")
    value = re.sub(r"\s+", " ", value).strip()
    return value


def _to_float(token: str) -> Optional[float]:
    """把 CAD 常见的小数逗号转换成 Python 浮点数。"""

# 空格可能来自 MTEXT 清洗，去除后再判定十进制分隔规则。
# 同时含逗号和点时，以最后出现者为小数分隔符，另一种视为千位分隔；
# 例如 1.234,5 与 1,234.5 都会稳定转换为 1234.5。
# 只含逗号时按机械图常见的十进制逗号处理，而不是直接删除。
# 转换失败返回 None，让上层判为非尺寸或使用原生几何 fallback，不抛全图异常。
    token = token.strip().replace(" ", "")
    if not token:
        return None
    # 机械图纸更常见 41,85 这样的十进制逗号；若同时出现点和逗号，则把
    # 最后出现的分隔符视作小数点，前面的分隔符视作千位符。
    if "," in token and "." in token:
        if token.rfind(",") > token.rfind("."):
            token = token.replace(".", "").replace(",", ".")
        else:
            token = token.replace(",", "")
    elif "," in token:
        token = token.replace(",", ".")
    try:
        return float(token)
    except ValueError:
        return None


def _parse_tolerance(normalized: str, nominal: Optional[float]) -> Tuple[Optional[Tolerance], str]:
    """解析公差，并返回去掉公差后的名义值文本。"""

# 解析顺序从语义最明确到最易歧义：对称 ±、非对称 +a/-b、极限尺寸 a/b。
# 返回的第二项是剥离公差后的名义值文本，供主解析器稳定选取名义数字。
# upper/lower 始终是相对名义值的有符号偏差，而不是上下极限绝对坐标。
# raw 保留匹配片段，可让验收人员核对每次公差转换。
    symmetric = re.search(r"(?:±|\+\s*/\s*-)\s*(" + _NUMBER + r")", normalized)
    if symmetric:
# 对称量即使误写负号也按幅值解释：上偏差 +a，下偏差 -a。
        amount = _to_float(symmetric.group(1))
        if amount is not None:
            amount = abs(amount)
            tol = Tolerance(amount, -amount, symmetric.group(0), "symmetric")
            return tol, normalized[: symmetric.start()] + normalized[symmetric.end() :]

    # 支持 +0.2/-0.1、+0.2 -0.1 和由 MTEXT 堆叠格式转换来的写法。
    asymmetric = re.search(
        r"\+\s*(" + _NUMBER.lstrip("[+-]?") + r")\s*(?:/|\s)\s*-\s*(" + _NUMBER.lstrip("[+-]?") + r")",
        normalized,
    )
    if asymmetric:
# 正则分别捕获显式 + 与 - 后的幅值，再在数据模型中恢复方向。
# 斜杠和空格两种分隔都接受，以覆盖普通 TEXT 与 MTEXT 堆叠清洗结果。
        upper = _to_float(asymmetric.group(1))
        lower_magnitude = _to_float(asymmetric.group(2))
        if upper is not None and lower_magnitude is not None:
            tol = Tolerance(abs(upper), -abs(lower_magnitude), asymmetric.group(0), "asymmetric")
            return tol, normalized[: asymmetric.start()] + normalized[asymmetric.end() :]

    # 极限尺寸写法，例如 10.20/9.80。为防止把比例或分数误识别成公差，
    # 只有两个正值且差值相对较小时才接受。
    limit = re.fullmatch(
        r"\s*(?:[RØΦ]\s*)?(" + _NUMBER + r")\s*/\s*(" + _NUMBER + r")\s*°?\s*",
        normalized,
        flags=re.IGNORECASE,
    )
    if limit:
# 极限尺寸必须占满整个规范化文字，避免把“比例 1/2”误认为尺寸公差。
# 输入上下值无需有序；max/min 统一得到物理上、下限。
# 没有独立名义值时取两极限中值，得到可逆且容易审计的相对偏差。
# 25% 相对跨度门槛排除大多数分数；scale>=1 使微小名义尺寸仍有稳定阈值。
        high = _to_float(limit.group(1))
        low = _to_float(limit.group(2))
        if high is not None and low is not None:
            upper_limit = max(high, low)
            lower_limit = min(high, low)
            centre = nominal
            if centre is None or centre in (high, low):
                centre = (upper_limit + lower_limit) / 2.0
            span = upper_limit - lower_limit
            scale = max(abs(centre), 1.0)
            if span <= scale * 0.25:
                tol = Tolerance(
                    upper_limit - centre,
                    lower_limit - centre,
                    limit.group(0).strip(),
                    "limits",
                )
                return tol, str(centre)
    return None, normalized


def _strip_quantity_prefix(value: str) -> str:
    """移除带明确径向符号的孔数/重复数量前缀。"""

    # ``4X Ø10`` 与 ``2-R5`` 的首个数字表示数量，不是名义尺寸。
    # 只有数量后紧跟 Ø/Φ/DIA/R/RAD 时才移除；普通 ``2-10`` 保持原样，
    # 以免把范围、零件编号或负号表达擅自解释为数量语法。
    return re.sub(
        r"^\s*\d+\s*(?:[X×]\s*|-\s*)(?=(?:Ø|Φ|R(?:AD(?:IUS)?)?|DIA(?:METER)?)\s*[+-]?(?:\d|[\.,]))",
        "",
        value,
        count=1,
        flags=re.IGNORECASE,
    ).lstrip()


# 类型判定的证据优先级是“显式文字符号 > 可信上下文提示 > 默认线性”。
# Ø/Φ/DIA 映射直径，行首 R/RAD 映射半径，°/DEG 映射角度，
# 行首 X/Y/Z 加等号或冒号映射坐标；行首限制可避免普通单词中的字母误命中。
# supplied_hint 来自原生 DIMENSION 类型或块名，只在文字没有更强符号时使用。
# prefix/suffix 保存规范显示语义，不直接复用可能带 AutoCAD 控制码的原文。
def _kind_from_text(value: str, supplied_hint: Optional[str]) -> Tuple[str, str, str]:
    hint = (supplied_hint or "").strip().lower()
    upper = _strip_quantity_prefix(value).upper().strip()
    prefix = ""
    suffix = ""
    if re.search(r"(?:Ø|Φ|\bDIA(?:METER)?\b)", upper):
        return "diameter", "Ø", suffix
    if re.match(r"^\s*(?:R|RAD(?:IUS)?\b)", upper):
        return "radius", "R", suffix
    if "°" in upper or re.search(r"\bDEG(?:REE)?S?\b", upper):
        return "angular", prefix, "°"
    if re.match(r"^\s*[XYZ]\s*(?:=|:)", upper):
        return "ordinate", upper.lstrip()[0], suffix
    if hint in {"linear", "aligned", "angular", "diameter", "radius", "ordinate"}:
        return hint, prefix, suffix
    return "linear", prefix, suffix


def parse_dimension_text(
    text: Any,
    kind_hint: Optional[str] = None,
    fallback_value: Optional[float] = None,
) -> ParsedDimensionText:
    """解析尺寸文字。

    ``fallback_value`` 主要供原生 DIMENSION 使用：其覆盖文字常为 ``<>``，真正
    的测量值来自实体几何。返回对象始终有效；无法证明是尺寸时
    ``is_dimension`` 为 ``False``。
    """

# 第一阶段做语义清洗和类型先验；第二阶段排除明确噪声并提取名义值/公差。
# fallback_value 只允许原生 DIMENSION 在 <> 或空覆盖文字下补入实体测量值。
# 普通散件不能凭周围一根线强行获得不存在的数字，这也是防误删的重要边界。
    raw = "" if text is None else str(text)
    normalized = strip_mtext_formatting(raw)
    kind, prefix, suffix = _kind_from_text(normalized, kind_hint)
    # 数量前缀保留在 normalized 审计文本中，但不参与名义值和公差取数。
    semantic_text = _strip_quantity_prefix(normalized)

    # 明确排除常见的非尺寸说明。带直径/半径/角度符号时则仍允许后续解析。
    upper = normalized.upper()
# 噪声词覆盖标题栏、图号、日期、数量、备注及常见形位公差术语。
# 采用单词边界避免短标记误伤包含相同字母片段的合法尺寸内容。
    obvious_noise = bool(
        re.search(
            r"\b(?:TYP|SCALE|SHEET|DATE|DWG|DRAWING|REV|QTY|NOTE|POSITION|"
            r"DATUM|FLATNESS|STRAIGHTNESS|PERPENDICULAR|PARALLELISM|PROFILE|"
            r"RUNOUT|CONCENTRICITY|SYMMETRY|TOLERANCE)\b",
            upper,
        )
    )
    # 使用竖线分隔的内容通常是爆炸后的形位公差框，而不是普通尺寸文字。
# 例如 |POSITION|0.05|A| 中的 0.05 是形位公差值，不是任务五类尺寸。
    if normalized.count("|") >= 2:
        obvious_noise = True
# 百分数和比例包含合法数字但没有测量点语义，必须作为通用噪声排除。
    if re.search(r"\d\s*%", normalized) or re.search(r"\d\s*:\s*\d", normalized):
        obvious_noise = True
# M10 等螺纹代号属于工艺说明，不纳入本任务的线性/径向五类结果。
    if re.match(r"^\s*M\s*\d", upper):  # 螺纹代号不属于任务书中的五类尺寸
        obvious_noise = True

# 首个数字作为名义值先验；公差解析会辨认后续数字并返回剥离后的文本。
    numbers = list(_NUMBER_RE.finditer(semantic_text))
    nominal = _to_float(numbers[0].group(0)) if numbers else None
    tolerance, nominal_text = _parse_tolerance(semantic_text, nominal)

    # 极限尺寸解析会把名义值更新为两极限的中值。
    if tolerance is not None and tolerance.notation == "limits":
# nominal_text 此时已是计算出的中心值，需要重新读取为最终名义值。
        middle_match = _NUMBER_RE.search(nominal_text)
        nominal = _to_float(middle_match.group(0)) if middle_match else nominal
    if nominal is None and fallback_value is not None:
# 只有调用方明确提供的原生几何值才可填补 <> 占位符。
        nominal = float(fallback_value)

    if nominal is not None and kind != "ordinate":
# 长度、半径、直径、角度都是非负物理量；坐标值允许位于原点负方向。
        nominal = abs(nominal)

    explicit_symbol = kind in {"diameter", "radius", "angular", "ordinate"}
    placeholder = semantic_text in {"", "<>", "< >"}
    is_dimension = (
        nominal is not None
        and not obvious_noise
        and (bool(numbers) or (placeholder and fallback_value is not None))
    )
    confidence = 0.0
    if is_dimension:
# 文字置信度只表达“像尺寸文字”的程度，仍给几何层留下判定空间：
# 可解析数字提供基础 0.58；显式五类符号、公差、可信 hint 是相互独立的证据。
# <> 配合原生 fallback 至少 0.82，因为这是合法 DXF 占位语义而非缺失数据。
# obvious_noise 是硬门禁，即使含数字和公差符号也不会进入候选。
        confidence = 0.58
        if explicit_symbol:
            confidence += 0.22
        if tolerance is not None:
            confidence += 0.10
        if kind_hint:
            confidence += 0.08
        if placeholder and fallback_value is not None:
            confidence = max(confidence, 0.82)

    return ParsedDimensionText(
# 完整对象同时携带原文、规范文本、分类、数值、公差、符号和分数，
# 使检测器与审计报告无需重复解析，并可逐项追踪误判原因。
        raw=raw,
        normalized=normalized,
        kind=kind,
        value=nominal,
        tolerance=tolerance,
        prefix=prefix,
        suffix=suffix,
        is_dimension=is_dimension,
        confidence=min(confidence, 1.0),
    )


def is_dimension_text(text: Any) -> bool:
    """快速判断字符串是否可能是任务书范围内的尺寸文本。"""

# 该便捷函数只执行文本级筛选；True 不代表周围图元一定构成尺寸，
# 更不代表标注处于游离状态。生产识别必须继续经过 DimensionDetector。
# 保持它无状态且无 CAD 依赖，便于批量预筛文字与单元测试。
    return parse_dimension_text(text).is_dimension


# 便于外部脚本使用的短别名。
# 两个别名引用同一函数对象，不包装参数，因此不会产生行为或性能差异。
# clean_text 适合只需要展示规范文字的调用方，parse_text 返回完整语义模型。
parse_text = parse_dimension_text
clean_text = strip_mtext_formatting


__all__ = [
    "ParsedDimensionText",
    "clean_text",
    "is_dimension_text",
    "parse_dimension_text",
    "parse_text",
    "strip_mtext_formatting",
]
