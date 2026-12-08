"""CAD 游离尺寸标注识别与重构系统。"""

# 顶层包只暴露稳定的数据模型和单文件流水线；GUI、REST 与可选依赖不会在
# import cad_reconstruct 时被隐式加载，便于离线脚本和最小安装环境使用。
from .models import ProcessingOptions, ProcessingReport
from .pipeline import process_file

# __all__ 是公共 Python 集成面的明确白名单；内部适配器仍可按模块路径高级调用。
__all__ = ["ProcessingOptions", "ProcessingReport", "process_file"]
# 版本与 CLI/API 展示保持一致，交付报告可据此追溯运行代码。
__version__ = "1.0.0"
