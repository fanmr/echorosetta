#!/usr/bin/env python3
"""提交前自检：语法、JSON、翻译完整性、版本号一致性。

    python scripts/check.py

不需要装依赖，CI 里跑的是同一个脚本。退出码非 0 表示有问题。
"""
from __future__ import annotations

import ast
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKIP_DIRS = {".git", "data", "data_local", "dist", "node_modules", ".workbuddy", "__pycache__"}

problems: list[str] = []
notes: list[str] = []


def skip(path: Path) -> bool:
    return any(part in SKIP_DIRS for part in path.parts)


def check_python() -> None:
    files = [p for p in ROOT.rglob("*.py") if not skip(p.relative_to(ROOT))]
    for p in files:
        try:
            ast.parse(p.read_text(encoding="utf-8"))
        except SyntaxError as exc:
            problems.append(f"Python 语法错误 {p.relative_to(ROOT)}:{exc.lineno} {exc.msg}")
    notes.append(f"Python 文件 {len(files)} 个，语法通过")


def check_json() -> None:
    files = [p for p in ROOT.rglob("*.json") if not skip(p.relative_to(ROOT))]
    for p in files:
        try:
            json.loads(p.read_text(encoding="utf-8"))
        except Exception as exc:
            problems.append(f"JSON 非法 {p.relative_to(ROOT)}: {exc}")
    notes.append(f"JSON 文件 {len(files)} 个，格式通过")


def _keys(obj, prefix="") -> set[str]:
    out: set[str] = set()
    if isinstance(obj, dict):
        for k, v in obj.items():
            path = f"{prefix}.{k}" if prefix else str(k)
            out.add(path)
            out |= _keys(v, path)
    return out


def check_translations() -> None:
    comp = ROOT / "custom_components" / "echorosetta"
    strings = comp / "strings.json"
    if not strings.exists():
        return
    base = _keys(json.loads(strings.read_text(encoding="utf-8")))
    trans_dir = comp / "translations"
    for p in sorted(trans_dir.glob("*.json")):
        other = _keys(json.loads(p.read_text(encoding="utf-8")))
        missing = base - other
        extra = other - base
        if missing:
            problems.append(f"{p.name} 缺少键: {', '.join(sorted(missing))}")
        if extra:
            problems.append(f"{p.name} 多出键: {', '.join(sorted(extra))}")
    if not problems:
        notes.append("翻译文件与 strings.json 键一致")


def check_integration_layout() -> None:
    """HACS 认死 custom_components/<domain>/：目录名、manifest 的 domain、hacs.json 必须对上。

    目录名和 domain 不一致时，HACS 会把文件装到 `custom_components/<目录名>/`，
    HA 却按 domain 去找，结果就是「装了但集成列表里找不到」，光看日志很难想到是这里。
    """
    before = len(problems)
    base = ROOT / "custom_components"
    if not base.is_dir():
        problems.append("缺少 custom_components/ 目录（HACS 要求集成放在这里）")
        return
    dirs = [p for p in sorted(base.iterdir()) if p.is_dir() and not p.name.startswith((".", "_"))]
    if len(dirs) != 1:
        problems.append(f"custom_components/ 下应当只有一个集成目录，实际 {len(dirs)} 个")
        return
    comp = dirs[0]
    manifest = comp / "manifest.json"
    if not manifest.exists():
        problems.append(f"custom_components/{comp.name}/ 缺少 manifest.json")
        return

    m = json.loads(manifest.read_text(encoding="utf-8"))
    if m.get("domain") != comp.name:
        problems.append(
            f"manifest 的 domain（{m.get('domain')}）与目录名（{comp.name}）不一致，HACS 会装错位置")
    for key in ("name", "version", "documentation", "issue_tracker", "codeowners"):
        if not m.get(key):
            problems.append(f"manifest.json 的 {key} 为空，HACS / HA 会报警告")

    hacs = ROOT / "hacs.json"
    if not hacs.exists():
        problems.append("缺少 hacs.json，HACS 不会把这个仓库认成集成")
    elif not json.loads(hacs.read_text(encoding="utf-8")).get("name"):
        problems.append("hacs.json 缺 name")

    if len(problems) == before:
        notes.append(f"集成目录 custom_components/{comp.name}，domain 与 hacs.json 一致")


def check_versions() -> None:
    init = (ROOT / "app" / "__init__.py").read_text(encoding="utf-8")
    m = re.search(r'__version__\s*=\s*"([^"]+)"', init)
    if not m:
        problems.append("app/__init__.py 找不到 __version__")
        return
    ver = m.group(1)

    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    tag = re.search(r"image:\s*echorosetta:([\w.\-]+)", compose)
    if tag and tag.group(1) != ver:
        problems.append(f"docker-compose.yml 镜像标签 {tag.group(1)} 与版本 {ver} 不一致")

    readme = ROOT / "README.md"
    if readme.exists():
        badge = re.search(r"version-([\d.]+)-", readme.read_text(encoding="utf-8"))
        if badge and badge.group(1) != ver:
            problems.append(f"README 徽章版本 {badge.group(1)} 与版本 {ver} 不一致")

        for cmd in re.findall(r"echorosetta:([\d.]+)", readme.read_text(encoding="utf-8")):
            if cmd != ver:
                problems.append(f"README 里的镜像标签 {cmd} 与版本 {ver} 不一致")

    # HACS 拿 release tag 当版本、HA 显示 manifest 里的 version，两边必须和采集器一致，
    # 否则一升级就出现「HACS 显示 0.4.0、HA 里还是 0.3.0」
    manifest = ROOT / "custom_components" / "echorosetta" / "manifest.json"
    if manifest.exists():
        mver = json.loads(manifest.read_text(encoding="utf-8")).get("version")
        if mver != ver:
            problems.append(f"HA 集成版本 {mver} 与采集器版本 {ver} 不一致（HACS 按 tag 发版，必须同步）")

    notes.append(f"采集器版本 {ver}")


def main() -> int:
    check_python()
    check_json()
    check_translations()
    check_integration_layout()
    check_versions()

    for n in notes:
        print(f"  {n}")
    if problems:
        print()
        for p in problems:
            print(f"  ✗ {p}")
        print(f"\n{len(problems)} 个问题需要处理")
        return 1
    print("\n全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
