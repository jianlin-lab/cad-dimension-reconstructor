"""允许使用 ``python -m cad_reconstruct`` 启动命令行。"""

from .cli import main


if __name__ == "__main__":
    # 复用 CLI 的参数校验、控制台编码保护与退出码，不维护第二套模块入口逻辑。
    raise SystemExit(main())
