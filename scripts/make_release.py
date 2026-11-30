#!/usr/bin/env python3
"""打发布包：产出 dist/echorosetta-<版本>.tar.gz 和同名 .sha256。

用法：
    python scripts/make_release.py
    python scripts/make_release.py --out /tmp/release

版本号取自 app/__init__.py 的 __version__。包只含 app/ 目录（不含 data/、
__pycache__、测试文件），采集器拿到后直接覆盖自己的代码目录。

发布方式：把这两个文件作为资产上传到 GitHub Release，tag 用 v<版本号>。
采集器的「关于 → 检查更新」只读 releases/latest，取 tag_name 当版本、
第一个 .tar.gz 当包，同一个 release 里有 .sha256 就顺带校验。
"""

import argparse
import hashlib
import os
import re
import tarfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DIST = os.path.join(ROOT, "dist")


def read_version():
    with open(os.path.join(ROOT, "app", "__init__.py"), encoding="utf-8") as f:
        m = re.search(r'__version__\s*=\s*"([^"]+)"', f.read())
    if not m:
        raise SystemExit("app/__init__.py 里没找到 __version__")
    return m.group(1)


def build(version, out_dir):
    os.makedirs(out_dir, exist_ok=True)
    name = "echorosetta-%s.tar.gz" % version
    path = os.path.join(out_dir, name)

    files = []
    for base, dirs, names in os.walk(os.path.join(ROOT, "app")):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        for n in sorted(names):
            if n.endswith((".pyc", ".pyo")):
                continue
            full = os.path.join(base, n)
            files.append((full, os.path.relpath(full, ROOT).replace(os.sep, "/")))

    with tarfile.open(path, "w:gz") as tf:
        for full, arc in files:
            info = tf.gettarinfo(full, arcname=arc)
            info.uid = info.gid = 0
            info.uname = info.gname = "root"
            info.mtime = int(os.path.getmtime(full))
            with open(full, "rb") as f:
                tf.addfile(info, f)

    with open(path, "rb") as f:
        digest = hashlib.sha256(f.read()).hexdigest()

    sum_path = path + ".sha256"
    with open(sum_path, "w", encoding="utf-8") as f:
        f.write("%s  %s\n" % (digest, name))
    return path, sum_path, name, digest, len(files)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=DIST, help="输出目录，默认 dist/")
    args = ap.parse_args()

    version = read_version()
    path, sum_path, name, digest, n = build(version, args.out)

    print("版本      %s" % version)
    print("包        %s（%d 个文件，%.0f KB）" % (path, n, os.path.getsize(path) / 1024))
    print("sha256    %s" % digest)
    print("校验文件  %s" % sum_path)
    print("\n下一步：在 GitHub 建 release，tag 用 v%s，把上面两个文件传成资产：" % version)
    print("  gh release create v%s %s %s --notes \"这次改了什么\"" % (version, path, sum_path))


if __name__ == "__main__":
    main()
