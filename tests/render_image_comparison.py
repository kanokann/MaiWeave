"""将两次隔离运行的行为观测整理成同步 PR 的审阅记录。"""
import json
from pathlib import Path
import sys


def cell(text):
    return str(text).replace("\n", " ").replace("|", "\\|").replace("@", "＠")[:320]


def render(official, fork):
    groups = {"已测场景表现一致": [], "行为有差异": [], "官方缺少对应功能入口": [], "需要人工核对": []}
    for label in sorted(official.keys() | fork.keys()):
        a = official.get(label, {})
        b = fork.get(label, {})
        left, right = (row.get("value", "待核对 " + row.get("error", "缺少观测")) for row in (a, b))
        if "value" not in a or "value" not in b:
            section = "需要人工核对"
        elif left == right:
            section = "已测场景表现一致"
        elif left in {"无此协议入口", "没有 ToAPIs 选项"}:
            section = "官方缺少对应功能入口"
        else:
            section = "行为有差异"
        groups[section].append(f"| {cell(label)} | {cell(left)} | {cell(right)} |")
    parts = ["<!-- maiweave-upstream-comparison -->", "## 官方 Release 与当前定制版", ""]
    for title, rows in groups.items():
        if rows:
            parts += [f"### {title}", "", "| 场景 | 官方 | 定制版 |", "|---|---|---|", *rows, ""]
    parts += ["发图行为跟随官方。本表比较新 Release 与 fork 当前版本，差异也可能来自上游新功能。ToAPIs 是唯一业务定制；官方协议达到相同效果时，复核实现后在同步 PR 采用。测试工具不兼容的项目标为待核对。"]
    return "\n".join(parts)


if __name__ == "__main__":
    files = [Path(name) for name in sys.argv[1:]]
    upstream, fork = (json.loads(path.read_text(encoding="utf-8")) for path in files[:2])
    files[2].write_text(render(upstream, fork) + "\n", encoding="utf-8")
