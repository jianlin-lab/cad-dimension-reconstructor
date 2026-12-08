# 未挂靠尺寸标注智能识别与测量点位重构系统

面向机械 CAD 图纸的本地离线工具。系统读取 DXF/DWG，识别坐标、线性、
半径、直径和角度五类尺寸标注，判断标注是否与几何实体挂靠，输出世界坐标
包围盒、尺寸值/公差和测量点，并把游离标注标准化为块，统一写入
`Dim_Reconstruct_Layer`。

## 交付内容

- DXF 原生解析、识别、重构和同版本保存；
- DWG 合规适配：推荐 ODA File Converter，可选 LibreDWG；
- 原生 `DIMENSION`、既有 `INSERT` 块和散件标注三条识别路径；
- JSON 结构化报告及保留 180 天的 JSONL 本地审计日志；
- Windows 图形界面、命令行和仅监听本机的 REST 服务；
- 五类标注、干扰项、块重构、坏文件和性能回归测试；
- PyInstaller Windows 可执行文件构建脚本。

> 重要边界：任务书要求的“综合直通率 ≥99%、误报率 ≤1%”必须在甲方提供的
> 50 个以上标准 CAD 样本上最终验收。本仓库提供可复现的合成测试和验收脚本，
> 不在缺少甲方真值数据时虚报这一统计指标。

## 1. 安装

Windows PowerShell：

```powershell
Set-ExecutionPolicy -Scope Process Bypass
.\install.ps1
```

或手动安装：

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[api]"
```

核心程序兼容 Python 3.8+。依赖按 Python 版本选择兼容的 ezdxf 版本；建议生产
环境使用 Python 3.10 或 3.11。

## 2. 使用

### 试跑一张合成图纸

```powershell
.\.venv\Scripts\cad-reconstruct.exe process .\examples\demo_input.dxf -o .\output\demo_rebuilt.dxf --report .\output\demo_rebuilt.report.json
```

[合成 DXF 示例](examples/README.md)覆盖五类尺寸标注，附有重构图纸和结构化报告。

### 图形界面

双击 `run_gui.bat`，选择输入图纸、输出路径和识别参数，然后点击“开始识别与
重构”。DWG 用户可在界面中指定 `ODAFileConverter.exe`。

### 命令行

```powershell
# 单文件
.\.venv\Scripts\cad-reconstruct.exe process input.dxf -o output.dxf

# 覆盖已有结果并保存报告
.\.venv\Scripts\cad-reconstruct.exe process input.dxf `
  -o output.dxf --report output.report.json --overwrite

# 递归批处理
.\.venv\Scripts\cad-reconstruct.exe batch .\input .\output --recursive

# 处理全部尺寸（默认只重构游离尺寸）
.\.venv\Scripts\cad-reconstruct.exe process input.dxf --all --overwrite
```

主要参数：

- `--tolerance`：测量点与几何实体的挂靠距离公差；
- `--cluster-radius-factor`：散件标注的空间聚类范围；
- `--min-confidence`：最低识别置信度；
- `--target-layer`：重构后的目标图层；
- `--dwg-backend`：`auto`、`oda` 或 `libredwg`；
- `--config`：参考 `config.example.toml` 的本地配置文件。

### 本地 REST 服务

```powershell
.\start_api.bat
```

接口文档位于 `http://127.0.0.1:8765/docs`，健康检查为 `/health`，处理接口为
`POST /v1/process`。服务默认只绑定环回地址，不会上传或外传图纸。

## 3. DWG 配置

ezdxf 本身只原生读写 DXF，不能把“可读 DXF”包装成 DWG 支持。本项目采用明确
的适配层：

1. 推荐安装 [ODA File Converter](https://www.opendesign.com/guestfiles/oda_file_converter)，
   它可在 DWG 与 DXF 间转换并支持审计；
2. 在 `config.toml` 中填写 `oda_executable`，或在 GUI/CLI 指定路径；
3. 默认 `output_version = "source"`，系统校验输入 DWG 六字节签名并按原文件
   代际写回；只有显式指定 `ACAD*` 才执行有意的版本转换；
4. LibreDWG 可作为开源备选，但其较新 DWG 写入仍属实验能力，不建议用于正式
   2007-2025 交付。

完整说明见 [docs/dwg-setup.md](docs/dwg-setup.md)。没有检测到合规转换器时，
系统会给出可操作的错误，不会改名伪造 DWG 文件。

## 4. 识别与重构原则

处理流程：

1. 读取模型空间、图层、块定义和二维几何实体；
2. 优先解析原生 `DIMENSION`，再分析尺寸块和含数值文本/箭头/尺寸线的散件；
3. 排除 `LEADER`、`MLEADER`、`TOLERANCE`、中心线等干扰；
4. 根据定义点及邻近几何计算挂靠状态；
5. 计算轴对齐最小外接矩形 `(MinX, MinY) - (MaxX, MaxY)`；
6. 保存尺寸类型、显示文本、数值、公差、测量起终点及置信度；
7. 散件或原生尺寸复制为唯一块，保持世界坐标视觉位置并删除原对象；
8. 已有尺寸块保留块结构，只统一引用和块内图元图层；
9. 先写临时文件并重新读取校验，成功后再原子替换目标输出。

详细设计见 [docs/architecture.md](docs/architecture.md)。

## 5. 输出

每次处理生成：

- 与输入扩展名一致的重构 CAD 文件；
- `*.report.json`：逐标注结果、世界坐标、重构块名、耗时和错误；
- `logs/*.jsonl`：处理时间、文件名、数量、耗时和问题统计。

日志不记录图纸正文或实体坐标，默认保留 180 天；可在配置文件中调整。

## 6. 测试与验收

```powershell
.\.venv\Scripts\python.exe -m pytest
$env:CAD_RECONSTRUCT_RUN_PERF = "1"
.\.venv\Scripts\python.exe -m pytest -m performance
.\.venv\Scripts\python.exe scripts\check_comment_ratio.py
```

验收矩阵、甲方标准样本的真值格式和统计方法见
[docs/acceptance.md](docs/acceptance.md)。正式验收时应至少准备：

- 50+ 个覆盖五类、不同大小/旋转角/块/组/散件的 CAD 样本；
- 20 个 AutoCAD 2007-2025 不同版本抽样文件；
- 包含公差框、引线、中心线及损坏文件的负样本；
- i7 / 16GB RAM / SSD 环境下的 200 实体以内性能样本；
- 连续 72 小时稳定性运行记录。

稳定性验收机可直接运行：

```powershell
.\.venv\Scripts\python.exe scripts\stability_run.py .\acceptance-input .\stability-output --hours 72
```

构建 EXE 后可复跑三入口冒烟（CLI 真处理、API 请求、GUI 启动）：

```powershell
.\scripts\smoke_executables.ps1
```

## 7. 构建 Windows 可执行文件

```powershell
.\build_windows.ps1
```

构建结果位于 `dist`：桌面版 `CAD尺寸标注重构.exe`、命令行版
`cad-reconstruct.exe` 和本机服务版 `cad-reconstruct-api.exe`。

## 8. 已知限制

- 没有 ODA/LibreDWG 时只处理 DXF；
- 极端自定义箭头、代理实体或第三方加密对象可能降低散件识别置信度；
- ACIS `REGION` 可作为小型面域箭头参与候选并会原样复制保存，但其边界能否
  计算取决于源文件中的 SAT/SAB 数据；正式“面域构成”验收仍需甲方提供由
  AutoCAD 生成的真实 REGION 样本；
- 修改共享块定义可能影响同名块的其他引用，因此实现会在需要时克隆为唯一块；
- 块或块记录带扩展字典时不会冒险克隆；该候选保持原样并在报告的
  `skipped_candidates` 中明确标记，待使用真实动态块样本制定资源映射策略；
- 自动几何挂靠属于可配置的距离判定，真实生产图纸应以甲方样本校准公差。

本项目不使用逆向工程工具，不联网传输图纸，也不会不可逆地降级或扁平化整个
CAD 文件。
