# 示例用法

以下命令均在本机执行。示例不会上传 CAD 文件。

目录内附有一套可直接演示的结果：

- `demo_input.dxf`：五类游离尺寸、一个正常挂靠尺寸及干扰图元；
- `demo_output.dxf`：已完成唯一块重构的输出；
- `demo_output.report.json`：与输出对应的严格 JSON 报告。

可用桌面版重新处理 `demo_input.dxf`，另存为新文件后对照上述结果。

## Python API

```python
from pathlib import Path

from cad_reconstruct.pipeline import process_file

source = Path("input.dxf")
target = Path("output_reconstructed.dxf")
report_file = Path("output_reconstructed.report.json")

report = process_file(
    source,
    target,
    options=None,
    report_path=report_file,
)

print(report.to_dict())
```

成功后应得到：

- 与输入同格式的输出 CAD；
- `Dim_Reconstruct_Layer` 图层；
- 每个待处理游离标注对应的标准块引用；
- 包含类型、BBox、数值、公差、测量点和处理统计的 JSON 报告。

## 使用处理选项

```python
from pathlib import Path

from cad_reconstruct.models import ProcessingOptions
from cad_reconstruct.pipeline import process_file

options = ProcessingOptions(
    target_layer="Dim_Reconstruct_Layer",
    association_tolerance=1.0,
    orphan_only=True,
    min_confidence=0.60,
)

report = process_file(
    Path("input.dxf"),
    Path("output.dxf"),
    options=options,
    report_path=Path("output.report.json"),
)

if not report.success:
    for message in report.errors:
        print(message)
```

`association_tolerance` 使用图纸单位。正式批处理前应以已知挂靠/游离的小样本校准，不要直接把容差设得很大。

## 命令行

处理 DXF：

```powershell
cad-reconstruct process .\input.dxf -o .\output.dxf --report .\output.report.json
```

允许覆盖已有输出：

```powershell
cad-reconstruct process .\input.dxf -o .\output.dxf --overwrite
```

批量处理目录：

```powershell
cad-reconstruct batch .\incoming .\processed --recursive
```

使用配置文件：

```powershell
cad-reconstruct process .\input.dwg -o .\output.dwg --config .\config.local.toml
```

DWG 需要先安装和配置合规转换器，详见 [Windows DWG 支持配置](../docs/dwg-setup.md)。

## 阅读结果

报告对象是 dataclass，并提供 `to_dict()`。典型检测项表达如下语义：

```json
{
  "source_handles": ["2F"],
  "kind": "linear",
  "is_orphan": true,
  "bbox": [100.0, 99.8, 140.0, 110.2],
  "value": 40.0,
  "tolerance": {
    "upper": 0.05,
    "lower": -0.02,
    "raw": "+0.05/-0.02",
    "notation": "deviation"
  },
  "measurement_points": [
    [100.0, 100.0, 0.0],
    [140.0, 100.0, 0.0]
  ],
  "reconstructed_block": "DIM_RECON_LINEAR_2F",
  "metadata": {
    "output_layer": "Dim_Reconstruct_Layer",
    "point_roles": ["start", "end"]
  }
}
```

字段命名以当前 `cad_reconstruct.models` 的 `to_dict()` 输出为准。坐标均为 WCS；测量点角色可从同序的 `metadata.point_roles` 读取，角度值以度为单位。

## 生成测试图纸

仓库的 `tests/synthetic_cad.py` 使用 `ezdxf` 动态生成坐标、线性、半径、直径、角度尺寸，以及挂靠标注和中心线/引线/形位公差框干扰项。样本生成在 pytest 的临时目录，不污染源码树：

```powershell
python -m pytest -q tests\test_pipeline_acceptance.py
```

合成样本只用于回归；正式 ≥99% 直通率和 ≤1% 误报率必须在甲方提供的至少 50 张真实 CAD 盲测集上计算。完整口径见 [交付验收方案](../docs/acceptance.md)。
