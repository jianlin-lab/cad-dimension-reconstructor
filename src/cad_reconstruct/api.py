"""仅监听本机的 REST 服务入口。

服务接收 CAD 文件并返回“处理后文件 + JSON 报告”的 ZIP。它不包含任何
外呼请求；默认绑定 127.0.0.1，符合图纸不得联网传输的要求。
"""

from __future__ import annotations

import argparse
import json
import shutil
import tempfile
import zipfile
from pathlib import Path
from typing import Optional

from .config import AppConfig
from .errors import CadReconstructError
from .pipeline import process_file

MAX_UPLOAD_BYTES = 256 * 1024 * 1024

# REST 接口只是本机集成层，不是公网服务。离线边界由三部分共同保证：
#
# - 进程只允许绑定 loopback 地址，拒绝 0.0.0.0、局域网 IP 和公网 IP；
# - 上传、处理、ZIP 打包全部发生在每请求独立的本地临时目录；
# - 核心流水线和 DWG 适配器没有网络调用，响应完成后临时目录自动清理。
#
# 文件响应必须等客户端下载完成后才能清理，因此成功路径使用 BackgroundTask；
# 所有异常路径则立即清理。接口不返回服务器绝对路径或 Python 堆栈。

try:
    # FastAPI 是可选 extra。核心 CLI/GUI 不导入本模块，因此没有安装服务依赖
    # 也不会影响桌面处理；只有显式启动 API 时才给出安装指引。
    from fastapi import FastAPI, File, Form, HTTPException, UploadFile
    from fastapi.concurrency import run_in_threadpool
    from fastapi.responses import FileResponse, HTMLResponse
    from starlette.background import BackgroundTask
except ImportError as exc:  # pragma: no cover - 只影响未安装 api extra 的环境
    raise RuntimeError("REST 服务依赖未安装，请执行：pip install 'cad-dim-reconstruct[api]'") from exc


app = FastAPI(
    title="CAD 未挂靠尺寸标注重构服务",
    version="1.0.0",
    # FastAPI 默认 Swagger 页面会引用公网 CDN 的脚本/样式；禁用自动页面后，
    # 下方 /docs 使用纯内联 HTML，浏览接口说明也不会产生任何网络外呼。
    docs_url=None,
    redoc_url=None,
)


@app.get("/docs", response_class=HTMLResponse, include_in_schema=False)
def local_docs() -> str:
    """返回不依赖 JavaScript、字体或 CDN 的本机接口说明。"""

    # 文档内容是编译进程序的常量，不读取用户输入，也不包含外部 URL。保留
    # /openapi.json 供本机工具使用，但普通浏览器打开 /docs 不会加载它或外链。
    return """<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>CAD 重构服务 · 本机文档</title>
  <style>
    body{font-family:"Microsoft YaHei UI",sans-serif;max-width:860px;margin:40px auto;padding:0 22px;color:#20252b;line-height:1.7}
    h1{font-size:26px} h2{margin-top:30px;font-size:19px} code{background:#eef1f4;padding:2px 6px;border-radius:4px}
    table{border-collapse:collapse;width:100%} th,td{border:1px solid #ccd2d8;padding:8px;text-align:left} .note{background:#eef7ef;padding:12px 16px}
  </style>
</head>
<body>
  <h1>CAD 未挂靠尺寸标注重构服务</h1>
  <p class="note">服务仅允许监听本机回环地址；本页不加载外部脚本、样式、字体或 CDN。</p>
  <h2>健康检查</h2>
  <p><code>GET /health</code> 返回版本、离线状态和进程健康状态。</p>
  <h2>处理图纸</h2>
  <p><code>POST /v1/process</code>，请求类型为 <code>multipart/form-data</code>；成功返回包含处理后 CAD 与 JSON 报告的 ZIP。</p>
  <table><thead><tr><th>字段</th><th>类型/默认值</th><th>说明</th></tr></thead><tbody>
    <tr><td>file</td><td>DXF 或 DWG，必填</td><td>最大 256MB；DWG 需本机合规转换器</td></tr>
    <tr><td>target_layer</td><td>Dim_Reconstruct_Layer</td><td>重构目标图层</td></tr>
    <tr><td>association_tolerance</td><td>1.0</td><td>挂靠判断公差</td></tr>
    <tr><td>min_confidence</td><td>0.60</td><td>最低识别置信度</td></tr>
    <tr><td>orphan_only</td><td>true</td><td>仅处理游离尺寸</td></tr>
    <tr><td>dwg_backend</td><td>auto</td><td>auto、oda 或 libredwg</td></tr>
  </tbody></table>
  <p>处理失败返回 4xx/5xx JSON 错误；输入文件和临时作业目录不会作为响应公开。</p>
</body>
</html>"""


@app.get("/health")
def health() -> dict:
    # 健康检查不触碰磁盘、转换器或 CAD 文件，适合本机进程监督器快速探活。
    # offline 字段是部署状态声明，不代表做网络检测，因而不会产生任何外呼。
    return {"status": "ok", "offline": True, "version": "1.0.0"}


def _safe_name(name: Optional[str]) -> str:
    # UploadFile.filename 来自请求，必须去除目录成分，避免路径穿越。
    # Path.name 同时剥离常见目录前缀；扩展名白名单又限制进入 CAD 流程的类型。
    # 服务端永远在随机 job_dir 下落盘，客户端文件名不能选择任意系统路径。
    candidate = Path(name or "input.dxf").name
    if Path(candidate).suffix.lower() not in (".dxf", ".dwg"):
        raise HTTPException(status_code=415, detail="仅支持 .dxf 或 .dwg 文件")
    return candidate


def _remove_tree(path: Path) -> None:
    # 该函数用于响应后台清理和异常清理，必须幂等。ignore_errors 防止 Windows
    # 杀毒软件的短暂占用把已发送成功的 HTTP 响应标记为失败。
    shutil.rmtree(str(path), ignore_errors=True)


@app.post("/v1/process", response_class=FileResponse)
async def process_endpoint(
    file: UploadFile = File(...),
    target_layer: str = Form("Dim_Reconstruct_Layer"),
    association_tolerance: float = Form(1.0),
    min_confidence: float = Form(0.60),
    orphan_only: bool = Form(True),
    dwg_backend: str = Form("auto"),
) -> FileResponse:
    # 先验证客户端名称，再创建作业文件。非法扩展名不会在磁盘留下临时目录。
    safe_name = _safe_name(file.filename)
    # 每个请求拥有独立随机目录；固定内部命名不会产生并发覆盖，也不会接触
    # 用户的原始上传路径。输出与报告名称均从已净化的 basename 派生。
    job_dir = Path(tempfile.mkdtemp(prefix="cad_reconstruct_api_"))
    input_path = job_dir / safe_name
    output_path = job_dir / (input_path.stem + "_reconstructed" + input_path.suffix.lower())
    report_path = job_dir / (output_path.name + ".report.json")
    archive_path = job_dir / (input_path.stem + "_delivery.zip")

    try:
        # 分块读取把内存占用限制在约 1 MiB；累计值在写下一块之前做上限判断。
        # 256 MiB 是接口防滥用边界，核心 CLI 对本机可信文件不施加此上传限制。
        total = 0
        with input_path.open("wb") as stream:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_UPLOAD_BYTES:
                    # 抛 HTTPException 后统一异常分支会移除已经写入的部分文件。
                    raise HTTPException(status_code=413, detail="文件超过 256MB 限制")
                stream.write(chunk)
        await file.close()

        # 表单字段经 AppConfig/ProcessingOptions 再次验证。服务仅暴露常用算法项，
        # 其余高级设置留给配置文件或 Python API，缩小远端请求可控制的范围。
        config = AppConfig()
        options = config.make_processing_options(
            {
                "target_layer": target_layer,
                "association_tolerance": association_tolerance,
                "min_confidence": min_confidence,
                "orphan_only": orphan_only,
            }
        )
        report = await run_in_threadpool(
            # CAD 解析和外部转换器调用是阻塞工作；放入线程池可保持 ASGI 事件
            # 循环响应健康检查。核心函数仍按单文件同步事务运行。
            process_file,
            input_path,
            output_path,
            options,
            report_path,
            {"backend": dwg_backend},
        )
        if not bool(getattr(report, "success", False)):
            # 流水线把坏图、转换器缺失、重构回滚等预期失败编码进报告，HTTP 层
            # 将其映射为 422；不生成一个看似成功但缺少 CAD 的空 ZIP。
            errors = list(getattr(report, "errors", ()) or ())
            detail = "；".join(str(item) for item in errors) or "CAD 文件处理失败"
            raise HTTPException(status_code=422, detail=detail)
        # 流水线通常已经写报告；这里兜底，确保服务响应始终包含机器可读结果。
        # 路径由服务端生成且与 CAD 不同；此兜底不会接受客户端任意报告路径。
        if not report_path.exists():
            payload = report.to_dict() if hasattr(report, "to_dict") else report
            report_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        with zipfile.ZipFile(str(archive_path), "w", compression=zipfile.ZIP_DEFLATED) as archive:
            # arcname 仅使用 basename，ZIP 内不包含服务器目录层级，避免泄露部署路径。
            archive.write(str(output_path), arcname=output_path.name)
            archive.write(str(report_path), arcname=report_path.name)
    except HTTPException:
        # 保留原 HTTP 状态码与可读 detail，同时清理所有部分上传/部分输出。
        _remove_tree(job_dir)
        raise
    except (CadReconstructError, OSError, ValueError) as exc:
        # 文件与参数类错误属于请求不可处理，统一为 422 而非服务器故障。
        _remove_tree(job_dir)
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        # 未预期异常映射 500；detail 不含 traceback，完整调试信息应留在本机日志。
        _remove_tree(job_dir)
        raise HTTPException(status_code=500, detail="处理失败：%s" % exc) from exc

    return FileResponse(
        # FileResponse 采用流式发送；BackgroundTask 在响应体传输结束后才删除目录，
        # 避免 Windows 在客户端尚未读完时提前移除打开中的 ZIP。
        path=str(archive_path),
        filename=archive_path.name,
        media_type="application/zip",
        background=BackgroundTask(_remove_tree, job_dir),
    )


def main() -> int:
    # 地址白名单是离线安全边界，而不只是默认值。显式传入 0.0.0.0 也必须拒绝，
    # 防止命令复制或部署脚本把含图纸上传能力的接口暴露给局域网/公网。
    parser = argparse.ArgumentParser(description="启动本地 CAD 重构 REST 服务")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    allowed_hosts = {"127.0.0.1", "localhost", "::1"}
    host = str(args.host).strip().lower()
    if host not in allowed_hosts:
        parser.error("--host 仅允许本机回环地址：127.0.0.1、localhost 或 ::1")
    import uvicorn

    # uvicorn 延迟导入，使模块健康检查/测试无需提前启动服务进程。
    # access_log 只记录本机 HTTP 元数据，不记录上传图纸内容。
    uvicorn.run(app, host=host, port=args.port, access_log=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
