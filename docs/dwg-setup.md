# Windows DWG 支持配置

## 1. 为什么需要转换器

核心引擎以 `ezdxf` 处理 DXF。DWG 是专有二进制格式，交付版不会自行逆向解析；DWG 输入/输出通过本机已获授权的转换器完成。推荐使用 ODA File Converter，备选为许可证条件满足项目要求的 LibreDWG 命令行工具。

整个流程离线执行，不上传图纸。输入 DWG 不会被原地覆盖。

## 2. 方案 A：ODA File Converter

1. 从 [Open Design Alliance 官方下载页](https://www.opendesign.com/guestfiles/oda_file_converter) 获取适用于 Windows 的安装包，并按组织许可政策完成安装。
2. 确认 `ODAFileConverter.exe` 的完整路径。常见安装位置类似：

   ```text
   C:\Program Files\ODA\ODAFileConverter\ODAFileConverter.exe
   ```

   实际目录可能包含版本号，必须以本机安装结果为准。
3. 复制仓库根目录的 `config.example.toml` 为自有配置文件，在 `[dwg]` 中填写：

   ```toml
   [dwg]
   backend = "oda"
   oda_executable = "C:\\Program Files\\ODA\\ODAFileConverter\\ODAFileConverter.exe"
   output_version = "source"
   ```

4. 用已知可打开的小 DWG 做闭环测试：

   ```powershell
   cad-reconstruct process .\input.dwg -o .\output.dwg --config .\config.local.toml
   ```

5. 在 AutoCAD 或受支持的 CAD 软件中重新打开 `output.dwg`，检查目标块、图层、颜色、线型和非目标图元。

默认 `output_version = "source"`：程序在启动转换器前读取并校验 DWG 前 6 字节签名，按 `AC1021 → ACAD2007`、`AC1024 → ACAD2010`、`AC1027 → ACAD2013`、`AC1032 → ACAD2018` 选择写回代际。AutoCAD 2018—2025 共用 AC1032；无法从该签名继续区分产品年份。未知或不支持的签名会直接失败，不交给转换器猜测。

只有确需有意转换时才显式填写 `ACAD2007`、`ACAD2010`、`ACAD2013` 或 `ACAD2018`（产品年份会规范到相应文件代际）。写回后程序再次检查输出 DWG 签名，并用同一转换器回转 DXF 解析；实际代际不符即判失败。正式验收必须使用真实 2007—2025 来源文件，不能只修改扩展名或版本字符串。

## 3. 方案 B：LibreDWG

只有在组织确认 [GNU LibreDWG](https://www.gnu.org/software/libredwg/) 的许可证和目标文件版本满足交付要求后，才启用该后端。配置两个可执行文件的完整路径：

```toml
[dwg]
backend = "libredwg"
libredwg_dwg2dxf = "C:\\Tools\\LibreDWG\\dwg2dxf.exe"
libredwg_dxf2dwg = "C:\\Tools\\LibreDWG\\dxf2dwg.exe"
```

`output_version = "source"` 同样适用于 LibreDWG；解析后的代际会转换为
`dxf2dwg --as r2007/r2010/r2013/r2018` 参数。显式 `ACAD*` 配置也按同一规则
规范为对应 `r` 代际。

若安装只提供单向转换，系统不得把 DXF 内容直接改名成 `.dwg`；应返回明确错误，并保留原文件。

## 4. 自动选择

`backend = "auto"` 时，程序按配置路径和受支持的常见安装位置寻找后端。生产交付建议写死完整路径，避免升级或多版本共存后选择错误程序。

命令行可以覆盖配置：

```powershell
cad-reconstruct process .\input.dwg -o .\output.dwg `
  --dwg-backend oda `
  --oda-path "C:\Program Files\ODA\ODAFileConverter\ODAFileConverter.exe" `
  --dwg-version ACAD2018
```

上例的 `--dwg-version ACAD2018` 是显式版本转换；省略该参数时默认沿用输入代际。

## 5. 临时目录与权限

DWG 处理会建立单次任务专用的临时目录，完成以下闭环：

```text
源 DWG -> 临时 DXF -> 重构 DXF -> 临时 DWG -> 重读校验 -> 最终输出
```

- 运行账户需要临时目录和输出目录的读写权限。
- 杀毒软件若隔离转换器，需由管理员按组织策略放行，不要关闭系统防护。
- 不要把临时目录配置到网络共享盘；任务书要求图纸只在本地处理。
- 转换失败时保留结构化错误，但不留下名称可误认作成功结果的空文件。

## 6. 诊断清单

### 找不到转换器

检查：

```powershell
Test-Path "C:\Program Files\ODA\ODAFileConverter\ODAFileConverter.exe"
```

如果返回 `False`，修正 `oda_executable`。不要把安装目录误填为可执行文件路径。

### 转换器返回成功但没有文件

1. 检查输入目录、输出目录是否为绝对路径；
2. 检查输出格式和版本参数；
3. 查看本地审计日志中的转换器退出码与输出目录清单；
4. 用 ODA File Converter 图形界面手工处理同一文件，确认源文件并未损坏。

### 中文文件名失败

把同一文件复制到纯 ASCII 的短路径测试。如果短路径成功，应升级转换器并检查系统区域设置；程序调用时应传递参数数组而非拼接 shell 字符串。

### 输出不能重新打开

此情况必须判为失败。确认输出版本与目标 CAD 软件兼容，并执行“转换后重新读取”校验。禁止仅依据文件存在或退出码 0 判定成功。

## 7. DWG 验收数据目录

DWG 自动测试不附带受版权或许可限制的样本。把获准使用的文件放到独立目录，并设置：

```powershell
$env:CAD_RECONSTRUCT_DWG_FIXTURES = "D:\acceptance\dwg"
python -m pytest -q -m dwg
```

建议文件名包含来源版本，例如 `linear_orphan_acad2007.dwg`，并在同目录保存不含图纸正文的 manifest：文件名、SHA-256、来源软件版本、预期目标数和批准用途。
