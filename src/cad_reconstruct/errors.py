"""对外稳定的异常类型。

异常消息会直接显示在 GUI、CLI 和本地 API 中，因此这里统一使用可操作的
中文说明，避免把底层库堆栈直接暴露给最终用户。
"""

# 异常层级刻意保持很小：入口可以统一捕获 CadReconstructError 返回可预期失败，
# 同时 Python 集成方仍能按文件、转换器和重构阶段做精确恢复。这里不携带 CAD
# 原文或二进制片段，避免错误经过 GUI/API/审计传播时泄露图纸内容。


class CadReconstructError(Exception):
    """系统可预期错误的基类。"""


class InvalidCadFileError(CadReconstructError):
    """文件损坏、扩展名不支持或 CAD 数据无法解析。"""


class DwgConverterUnavailableError(CadReconstructError):
    """处理 DWG 时没有找到获授权的转换器。"""


class ConversionError(CadReconstructError):
    """外部 CAD 转换器返回失败或没有生成目标文件。"""


class ReconstructionError(CadReconstructError):
    """识别结果存在，但无法在不破坏图纸的前提下完成重构。"""
