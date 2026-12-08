"""Windows 离线桌面界面。

GUI 使用 Python 自带 Tkinter，不引入浏览器或云端依赖。耗时操作放到后台
线程，避免较大 CAD 文件处理时窗口无响应。
"""

from __future__ import annotations

import json
import os
import threading
import traceback
from pathlib import Path
from typing import Optional

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from .config import AppConfig
from .pipeline import process_file

# Tkinter 事件循环只能从创建控件的主线程安全访问。界面采用严格的线程边界：
#
# - 主线程读取 StringVar/BooleanVar、做路径确认并更新控件；
# - 工作线程只接收普通 Path/float/str/bool，执行配置加载和 CAD 流水线；
# - 工作线程通过 ``after(0, ...)`` 把成功或失败结果投递回主线程；
# - 守护线程保证用户关闭窗口时不会留下无法退出的后台 UI 进程。
#
# GUI 不实现第二套识别或保存逻辑，而是调用与 CLI/API 相同的 process_file。
# 因此路径安全、DWG 合规转换、重构回滚、回读校验和审计语义在所有入口一致。


class ReconstructApp(tk.Tk):
    """单任务 Windows 桌面壳；一次只运行一张图纸的原子处理。"""

    def __init__(self) -> None:
        # 先构造根窗口和全部 Tk 变量，再创建绑定控件。Tk 变量归属于当前 Tcl
        # 解释器，不能在后台线程临时创建或读取。
        super().__init__()
        self.title("未挂靠尺寸标注智能识别与重构系统")
        self.geometry("860x640")
        self.minsize(760, 560)
        self.input_var = tk.StringVar()
        self.output_var = tk.StringVar()
        self.config_var = tk.StringVar()
        self.layer_var = tk.StringVar(value="Dim_Reconstruct_Layer")
        self.tolerance_var = tk.StringVar(value="1.0")
        self.confidence_var = tk.StringVar(value="0.60")
        self.oda_var = tk.StringVar()
        self.orphan_var = tk.BooleanVar(value=True)
        self.status_var = tk.StringVar(value="就绪")
        # 所有默认值与 ProcessingOptions/CLI 保持一致，减少同一图纸因入口不同
        # 得到不同候选集合的风险。配置文件或表单值仍可在运行时覆盖。
        self._build_widgets()

    def _build_widgets(self) -> None:
        # 布局分为路径、算法参数、动作状态和只读日志四区。这里仅构造控件，
        # 不触碰磁盘或加载配置，窗口可在缺少 DWG 转换器的机器上正常启动。
        root = ttk.Frame(self, padding=18)
        root.pack(fill=tk.BOTH, expand=True)
        ttk.Label(root, text="CAD 尺寸标注重构", font=("Microsoft YaHei UI", 18, "bold")).pack(anchor=tk.W)
        ttk.Label(root, text="本机离线处理 DXF；DWG 需 ODA File Converter 或 LibreDWG。", foreground="#555").pack(
            anchor=tk.W, pady=(2, 16)
        )

        form = ttk.Frame(root)
        form.pack(fill=tk.X)
        # 四行使用统一 helper，路径输入框随窗口拉伸；浏览按钮仅帮助选择，
        # 用户仍可粘贴网络隔离环境中的绝对/相对本地路径。
        self._path_row(form, 0, "输入图纸", self.input_var, self._choose_input)
        self._path_row(form, 1, "输出图纸", self.output_var, self._choose_output)
        self._path_row(form, 2, "配置文件", self.config_var, self._choose_config)
        self._path_row(form, 3, "ODA 转换器", self.oda_var, self._choose_oda)

        settings = ttk.LabelFrame(root, text="识别参数", padding=12)
        # 数值先保留为字符串，点击运行时一次性验证。这样用户编辑中的临时空值
        # 不会触发 Tk 回调异常，也不会在尚未确认时启动任何任务。
        settings.pack(fill=tk.X, pady=14)
        ttk.Label(settings, text="目标图层").grid(row=0, column=0, sticky=tk.W)
        ttk.Entry(settings, textvariable=self.layer_var, width=30).grid(row=0, column=1, padx=(8, 22), sticky=tk.W)
        ttk.Label(settings, text="挂靠公差").grid(row=0, column=2, sticky=tk.W)
        ttk.Entry(settings, textvariable=self.tolerance_var, width=10).grid(row=0, column=3, padx=(8, 22), sticky=tk.W)
        ttk.Label(settings, text="最低置信度").grid(row=0, column=4, sticky=tk.W)
        ttk.Entry(settings, textvariable=self.confidence_var, width=10).grid(row=0, column=5, padx=(8, 0), sticky=tk.W)
        ttk.Checkbutton(settings, text="只重构游离尺寸", variable=self.orphan_var).grid(
            row=1, column=0, columnspan=3, sticky=tk.W, pady=(10, 0)
        )

        buttons = ttk.Frame(root)
        buttons.pack(fill=tk.X)
        # 任务运行期间 run_button 会禁用，防止两条线程同时写相同输出路径。
        # “打开输出目录”不启动处理，也不会上传或调用外部网络程序。
        self.run_button = ttk.Button(buttons, text="开始识别与重构", command=self._start)
        self.run_button.pack(side=tk.LEFT)
        ttk.Button(buttons, text="打开输出目录", command=self._open_output_dir).pack(side=tk.LEFT, padx=8)
        ttk.Label(buttons, textvariable=self.status_var).pack(side=tk.RIGHT)

        self.log = tk.Text(root, height=18, wrap=tk.WORD, font=("Consolas", 10), state=tk.DISABLED)
        # 文本框默认 DISABLED，用户不能误编辑后把界面内容当作实际报告；机器可读
        # 的权威结果始终是输出旁的 UTF-8 JSON 文件。
        self.log.pack(fill=tk.BOTH, expand=True, pady=(12, 0))

    def _path_row(self, parent: ttk.Frame, row: int, label: str, variable: tk.StringVar, command: object) -> None:
        # command 是 Tk 可调用对象而非立即执行结果；column 1 权重确保长中文路径
        # 尽可能完整展示，不改变 StringVar 中的真实值。
        ttk.Label(parent, text=label, width=12).grid(row=row, column=0, sticky=tk.W, pady=5)
        ttk.Entry(parent, textvariable=variable).grid(row=row, column=1, sticky=tk.EW, padx=(0, 8), pady=5)
        ttk.Button(parent, text="浏览…", command=command).grid(row=row, column=2, pady=5)
        parent.columnconfigure(1, weight=1)

    def _choose_input(self) -> None:
        # 文件对话框的过滤器只改善选择体验，真正的扩展名/结构检查仍由流水线做。
        # 选中输入后生成“同目录 + _reconstructed + 同后缀”的安全默认输出。
        value = filedialog.askopenfilename(filetypes=(("CAD 文件", "*.dxf *.dwg"), ("全部文件", "*.*")))
        if value:
            self.input_var.set(value)
            path = Path(value)
            self.output_var.set(str(path.with_name(path.stem + "_reconstructed" + path.suffix.lower())))

    def _choose_output(self) -> None:
        # 默认后缀从输入继承，支持 DXF/DWG 格式保持；用户手工改成另一后缀时，
        # CadDocumentSession.save 会拒绝而不会进行不可逆格式转换。
        suffix = Path(self.input_var.get() or "output.dxf").suffix or ".dxf"
        value = filedialog.asksaveasfilename(defaultextension=suffix, filetypes=(("CAD 文件", "*.dxf *.dwg"),))
        if value:
            self.output_var.set(value)

    def _choose_config(self) -> None:
        # GUI 只接受本地 TOML 路径。配置解析发生在工作线程，较慢磁盘不会冻结窗口。
        value = filedialog.askopenfilename(filetypes=(("TOML 配置", "*.toml"),))
        if value:
            self.config_var.set(value)

    def _choose_oda(self) -> None:
        # 这里只记录用户本机获授权转换器路径；不会下载、安装或修改系统 PATH。
        # DXF 处理不要求选择 ODA，DWG 流水线会在缺失时给出明确诊断。
        value = filedialog.askopenfilename(filetypes=(("ODA File Converter", "ODAFileConverter.exe"), ("程序", "*.exe")))
        if value:
            self.oda_var.set(value)

    def _append(self, text: str) -> None:
        # 该方法只由主线程直接调用或通过 after 调用。短暂切换 NORMAL 是 Tk Text
        # 追加内容的必要步骤，完成后立即恢复只读并滚动到最新状态。
        self.log.configure(state=tk.NORMAL)
        self.log.insert(tk.END, text.rstrip() + "\n")
        self.log.see(tk.END)
        self.log.configure(state=tk.DISABLED)

    def _start(self) -> None:
        # 前置校验全部在创建线程之前完成，失败不会禁用按钮、创建报告或触碰 CAD。
        # Path.resolve 用于识别 ``.``/``..`` 指向同一文件的输入输出组合。
        input_path = Path(self.input_var.get()).expanduser()
        output_path = Path(self.output_var.get()).expanduser()
        if not input_path.is_file():
            messagebox.showerror("输入错误", "请选择存在的 DXF/DWG 文件。")
            return
        if not output_path.name:
            messagebox.showerror("输出错误", "请选择输出路径。")
            return
        if input_path.resolve() == output_path.resolve():
            # GUI 没有“原地覆盖”模式；即使用户确认覆盖，也只能覆盖独立目标文件。
            messagebox.showerror("输出错误", "输出路径不能与输入图纸相同，请另存为新文件。")
            return
        report_path = output_path.with_suffix(output_path.suffix + ".report.json")
        if output_path.is_dir() or report_path.is_dir():
            messagebox.showerror("输出错误", "CAD 输出和 JSON 报告路径都必须是文件，不能是目录。")
            return
        if report_path.resolve() in {input_path.resolve(), output_path.resolve()}:
            # 虽然自动命名通常不会冲突，仍保留显式防线，避免特殊路径/平台规则
            # 让 JSON 报告覆盖输入或输出 CAD。
            messagebox.showerror("输出错误", "报告路径不能与输入或输出图纸相同。")
            return
        existing_outputs = []
        if output_path.exists():
            existing_outputs.append("CAD 输出：%s" % output_path)
        if report_path.exists():
            existing_outputs.append("JSON 报告：%s" % report_path)
        if existing_outputs and not messagebox.askyesno(
            "覆盖确认",
            "以下交付文件已存在，继续将覆盖：\n\n" + "\n".join(existing_outputs),
        ):
            # CAD 与报告共享一次明确确认；用户不会在只看到 CAD 提示时意外覆盖
            # 另一份可能用于验收留档的旧 JSON 报告。
            return
        try:
            # 表单转换与模型验证分层：这里给出即时“必须是数字”，ProcessingOptions
            # 随后继续检查正数、置信度范围等业务约束。
            tolerance = float(self.tolerance_var.get())
            confidence = float(self.confidence_var.get())
        except ValueError:
            messagebox.showerror("参数错误", "挂靠公差和最低置信度必须是数字。")
            return
        self.run_button.configure(state=tk.DISABLED)
        # 在创建线程前锁定 UI 状态，用户快速双击也只能启动一次任务。
        self.status_var.set("处理中…")
        self._append("开始处理：%s" % input_path)
        # Tk 变量只在 UI 线程读取，再把普通 Python 值交给工作线程。
        # 这一快照还保证用户在任务运行中编辑输入框不会改变正在处理的路径/参数。
        config_path = Path(self.config_var.get()) if self.config_var.get() else None
        layer = self.layer_var.get().strip() or "Dim_Reconstruct_Layer"
        orphan_only = bool(self.orphan_var.get())
        oda_executable = self.oda_var.get().strip()
        worker = threading.Thread(
            target=self._run_job,
            args=(
                input_path,
                output_path,
                tolerance,
                confidence,
                config_path,
                layer,
                orphan_only,
                oda_executable,
            ),
            daemon=True,
        )
        # start 立即返回事件循环；进度状态已显示，窗口仍可移动和重绘。
        worker.start()

    def _run_job(
        self,
        input_path: Path,
        output_path: Path,
        tolerance: float,
        confidence: float,
        config_path: Optional[Path],
        layer: str,
        orphan_only: bool,
        oda_executable: str,
    ) -> None:
        # 本函数运行在工作线程，禁止直接访问控件或 Tk 变量。所有输入都是 _start
        # 捕获的普通不可变值，所有 UI 输出都通过 self.after 投递。
        try:
            # TOML 先加载，再由当前表单值覆盖常用参数；空 ODA 路径不会覆盖配置。
            config = AppConfig.load(config_path)
            options = config.make_processing_options(
                {
                    "target_layer": layer,
                    "association_tolerance": tolerance,
                    "min_confidence": confidence,
                    "orphan_only": orphan_only,
                }
            )
            adapter = config.adapter_options({"oda_executable": oda_executable})
            # 报告始终与输出同目录、同基础名并追加 .report.json，且不等于 CAD。
            report_path = output_path.with_suffix(output_path.suffix + ".report.json")
            report = process_file(input_path, output_path, options=options, report_path=report_path, adapter_options=adapter)
            payload = report.to_dict() if hasattr(report, "to_dict") else report
            if bool(getattr(report, "success", False)):
                # success 只有在输出回读和原子替换后成立；此时才向用户显示完成。
                self.after(0, self._job_succeeded, output_path, report_path, payload)
            else:
                # 可预期坏图/转换器错误由报告返回而非抛异常，必须显式走失败 UI。
                errors = list(getattr(report, "errors", ()) or ())
                detail = "；".join(str(item) for item in errors) or "CAD 文件处理失败"
                self.after(0, self._job_failed, detail)
        except Exception as exc:
            # 未预期异常保留 traceback 到本机日志框便于开发排障；弹窗只显示首行，
            # 不让长堆栈遮挡用户，同时线程异常不会直接终止 Tk 主循环。
            detail = "%s\n%s" % (exc, traceback.format_exc())
            self.after(0, self._job_failed, detail)

    def _job_succeeded(self, output: Path, report: Path, payload: object) -> None:
        # 该回调由 Tk 主线程执行。先恢复按钮/状态，再展示完整结构化摘要和路径。
        self.run_button.configure(state=tk.NORMAL)
        self.status_var.set("完成")
        self._append(json.dumps(payload, ensure_ascii=False, indent=2))
        # GUI Text 原生支持 Unicode，不受 Windows 控制台 GBK 限制。
        self._append("输出：%s\n报告：%s" % (output, report))
        messagebox.showinfo("处理完成", "已生成处理后图纸和 JSON 报告。")

    def _job_failed(self, detail: str) -> None:
        # 失败也必须恢复按钮，允许用户修正配置或图纸后在同一进程内重试。
        # pipeline 的原子事务保证此处不会指向半写入的正式输出文件。
        self.run_button.configure(state=tk.NORMAL)
        self.status_var.set("失败")
        self._append(detail)
        messagebox.showerror("处理失败", detail.splitlines()[0])

    def _open_output_dir(self) -> None:
        # 即使尚未选择输出，也安全回退当前目录的父解析结果；Windows 使用系统
        # 文件管理器，本项目不自行嵌入文件预览或把目录发送到外部程序。
        target = Path(self.output_var.get() or ".").expanduser().resolve().parent
        if os.name == "nt":
            os.startfile(str(target))  # type: ignore[attr-defined]
        else:  # pragma: no cover - 主要交付平台为 Windows
            # 非 Windows 仍给出可复制路径，不假设存在 xdg-open/open 命令。
            messagebox.showinfo("输出目录", str(target))


def main() -> int:
    # Tk 主循环必须位于主线程；窗口关闭后自然返回 0。具体任务失败通过界面提示
    # 和 JSON/审计记录表达，不会因为后台工作线程异常导致进程静默退出。
    app = ReconstructApp()
    app.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
