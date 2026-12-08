"""TOML 配置加载。

配置模块只读取本地文件，不访问网络。命令行参数可覆盖配置文件；未识别的
键会被忽略，从而允许新旧版本之间平滑迁移。
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any, Dict, Optional

try:  # Python 3.11 以后由标准库提供；3.8-3.10 使用轻量 tomli。
    import tomllib  # type: ignore[attr-defined]
except ImportError:  # pragma: no cover - 仅旧版 Python 进入
    import tomli as tomllib  # type: ignore[no-redef]

from .models import ProcessingOptions

# 配置合并采用“内置模型默认值 < TOML < 当前入口显式覆盖”的单向优先级。
# None/空字符串代表入口未提供，不会无意擦除部署文件中的路径或阈值；所有方法
# 都返回新 dict/dataclass，不修改加载后的 AppConfig，因而可安全复用于多个任务。


@dataclass
class AppConfig:
    """应用级配置，分离算法参数、DWG 适配器和审计策略。"""

    processing: Dict[str, Any] = field(default_factory=dict)
    dwg: Dict[str, Any] = field(default_factory=dict)
    audit: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Optional[Path]) -> "AppConfig":
        # path=None 是无配置文件的正常模式。TOML 按二进制流读取，让 tomllib
        # 依据规范处理 UTF-8，而不是受 Windows 默认文本编码影响。
        if path is None:
            return cls()
        config_path = Path(path).expanduser().resolve()
        with config_path.open("rb") as stream:
            payload = tomllib.load(stream)
        # 只提取三个命名区；未知顶层区留给未来版本，旧程序读取新配置时不会崩溃。
        return cls(
            processing=dict(payload.get("processing", {})),
            dwg=dict(payload.get("dwg", {})),
            audit=dict(payload.get("audit", {})),
        )

    def make_processing_options(self, overrides: Optional[Dict[str, Any]] = None) -> ProcessingOptions:
        """仅把模型实际支持的键传给 ``ProcessingOptions``。

        这种白名单式合并避免配置拼写错误悄悄变成对象属性，也允许核心模型
        在后续版本新增参数而不破坏旧配置。
        """

        merged = dict(self.processing)
        # 复制后合并保证 AppConfig.processing 保持原始部署快照，后续任务可以使用
        # 不同的 CLI/GUI 覆盖而互不影响。
        for key, value in (overrides or {}).items():
            if value is not None:
                merged[key] = value
        valid_names = {item.name for item in fields(ProcessingOptions)}
        # 最终构造 dataclass 会执行范围/类型校验；这里只负责字段白名单，不重复
        # 业务规则，以免默认值或校验条件在两个模块间漂移。
        return ProcessingOptions(**{key: value for key, value in merged.items() if key in valid_names})

    def adapter_options(self, overrides: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        # 空字符串常来自 GUI 未选择可执行文件，应视为“没有覆盖”，从而保留 TOML
        # 中经过部署验收的 ODA/LibreDWG 路径。
        result = dict(self.dwg)
        for key, value in (overrides or {}).items():
            if value not in (None, ""):
                result[key] = value
        return result

    def audit_options(self, overrides: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        # retention_days=0 是有效显式值，故这里只忽略 None，不能用 truthiness。
        result = dict(self.audit)
        for key, value in (overrides or {}).items():
            if value is not None:
                result[key] = value
        return result
