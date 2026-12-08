"""按可复现口径检查 Python 核心源码注释率。

口径为“注释或文档字符串覆盖的非空物理行 / 全部非空物理行”。文档字符串
只统计 AST 认定的模块、类和函数 docstring，不把普通字符串常量冒充注释。
"""

from __future__ import annotations

import argparse
import ast
import io
from pathlib import Path
import tokenize
from typing import Iterable, Set, Tuple


LineKey = Tuple[Path, int]


def _docstring_lines(tree: ast.AST, path: Path) -> Set[LineKey]:
    lines: Set[LineKey] = set()
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if not isinstance(body, list) or not body:
            continue
        expression = body[0]
        if not isinstance(expression, ast.Expr):
            continue
        value = expression.value
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            end = int(getattr(value, "end_lineno", value.lineno))
            lines.update((path, row) for row in range(value.lineno, end + 1))
    return lines


def measure(paths: Iterable[Path]) -> Tuple[int, int, float]:
    """返回注释行、非空行和比例。"""

    all_lines: Set[LineKey] = set()
    comment_lines: Set[LineKey] = set()
    for path in paths:
        source = path.read_text(encoding="utf-8")
        all_lines.update(
            (path, row)
            for row, line in enumerate(source.splitlines(), start=1)
            if line.strip()
        )
        for token in tokenize.generate_tokens(io.StringIO(source).readline):
            if token.type == tokenize.COMMENT:
                comment_lines.update(
                    (path, row)
                    for row in range(token.start[0], token.end[0] + 1)
                )
        comment_lines.update(_docstring_lines(ast.parse(source), path))
    covered = len(all_lines.intersection(comment_lines))
    total = len(all_lines)
    return covered, total, covered / total if total else 1.0


def main() -> int:
    parser = argparse.ArgumentParser(description="检查核心 Python 源码注释率")
    parser.add_argument("--root", type=Path, default=Path("src/cad_reconstruct"))
    parser.add_argument("--minimum", type=float, default=0.25)
    args = parser.parse_args()
    files = sorted(args.root.glob("*.py"))
    comments, total, ratio = measure(files)
    print(
        "注释/文档行：{}，非空源码行：{}，注释率：{:.2%}（门槛：{:.2%}）".format(
            comments, total, ratio, args.minimum
        )
    )
    return 0 if ratio >= args.minimum else 1


if __name__ == "__main__":
    raise SystemExit(main())

