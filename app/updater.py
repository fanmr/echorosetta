"""自更新：检查新版本 → 下载发布包 → 校验 → 覆盖代码 → 重启进程。

设计取舍：不要求 docker 权限。只把 `APP_ROOT/app` 下的代码换成新包，然后让进程
退出，由 compose 的 `restart: unless-stopped` 把容器重新拉起来，新代码随即生效。

代价要知道：`docker compose up -d --build` 会重建镜像，把这里的升级覆盖回去
（镜像里是构建时的代码）。所以「容器内自更新」适合快速修 bug，长期还是要更新镜像。

更新源固定为 GitHub Releases，不支持自定义 URL（也就没有「更新源」这一项配置）：
  GET https://api.github.com/repos/<REPO>/releases/latest
  → tag_name 当版本号，第一个 .tar.gz 资产当包；
    同一个 release 里如果还有 .sha256 资产，会下载来校验（可选，放上去就校验）
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import __version__
from .config import DATA_DIR

# 打包后代码在 <root>/app，开发时也是仓库根/app
APP_ROOT = os.environ.get("APP_ROOT") or os.path.dirname(
    os.path.dirname(os.path.abspath(__file__)))
PKG = "app"                      # 代码目录名，相对 APP_ROOT
WORK = os.path.join(DATA_DIR, "update")
MAX_BYTES = 32 * 1024 * 1024     # 32MB，防止被塞一个巨型包
UA = "echorosetta-updater"

# 只从本项目的 GitHub Releases 取包。改 fork 的话用环境变量覆盖，不用改代码
REPO = os.environ.get("ECHOROSETTA_REPO") or "fanmr/echorosetta"


def release_api():
    return "https://api.github.com/repos/%s/releases/latest" % REPO


# 只允许从 GitHub 的域名下载，避免升级入口被当成任意 URL 下载器
GH_HOSTS = ("github.com", "api.github.com", "objects.githubusercontent.com",
            "codeload.github.com", "raw.githubusercontent.com")


def _github_url(url):
    host = (urllib.parse.urlparse(str(url)).hostname or "").lower()
    if host not in GH_HOSTS:
        raise ValueError("升级包只允许从 GitHub 下载，当前地址是 %s" % (host or "未知"))
    return url


def current():
    return __version__


# ---------------- 版本比较 ----------------
def _vkey(v):
    """'v0.2.1' / '0.2.1-beta' → (0, 2, 1)。取不出数字就当 0。"""
    nums = re.findall(r"\d+", str(v or ""))
    return tuple(int(x) for x in nums[:4]) if nums else (0,)


def is_newer(remote, local=None):
    return _vkey(remote) > _vkey(local or __version__)


# ---------------- 进度 ----------------
# 升级过程只有几十秒，前端每 0.6 秒问一次就够。只存内存：
# 进程一重启（升级的最后一步）就清零，正好表示「这一轮结束了」。
_PROGRESS = {"active": False, "percent": 0, "stage": "", "error": ""}
_PROGRESS_LOCK = threading.Lock()


def _set_progress(percent=None, stage=None, active=None, error=None):
    with _PROGRESS_LOCK:
        if percent is not None:
            _PROGRESS["percent"] = int(max(0, min(100, percent)))
        if stage is not None:
            _PROGRESS["stage"] = stage
        if active is not None:
            _PROGRESS["active"] = bool(active)
            if active:
                _PROGRESS["error"] = ""
        if error is not None:
            _PROGRESS["error"] = error
            _PROGRESS["active"] = False


def progress():
    """给前端看的进度快照。"""
    with _PROGRESS_LOCK:
        return dict(_PROGRESS)


def _download(url, dest, lo=10, hi=70):
    """边下边报进度：有 Content-Length 就按字节换算，没有就停在 hi 之前。"""
    if not str(url).lower().startswith(("http://", "https://")):
        raise ValueError("更新源必须是 http(s) 地址")
    req = urllib.request.Request(url, headers={
        "User-Agent": UA, "Accept": "application/octet-stream"})
    with urllib.request.urlopen(req, timeout=90) as r:
        total = int(r.headers.get("Content-Length") or 0)
        got = 0
        with open(dest, "wb") as f:
            while True:
                chunk = r.read(64 * 1024)
                if not chunk:
                    break
                got += len(chunk)
                if got > MAX_BYTES:
                    raise ValueError("发布包过大（>%dMB）" % (MAX_BYTES // 1024 // 1024))
                f.write(chunk)
                if total:
                    # 留 1% 给「写完文件」这一下，进度条不会停在 70% 不动
                    _set_progress(lo + (hi - lo - 1) * got / total)
    return got


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()



# ---------------- 取数据 ----------------
def _get(url, timeout=20, limit=MAX_BYTES):
    if not str(url).lower().startswith(("http://", "https://")):
        raise ValueError("更新源必须是 http(s) 地址")
    req = urllib.request.Request(url, headers={
        "User-Agent": UA, "Accept": "application/vnd.github+json, application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        blob = r.read(limit + 1)
    if len(blob) > limit:
        raise ValueError("响应过大（>%dMB）" % (limit // 1024 // 1024))
    return blob


def _manifest(data):
    """GitHub Releases API 的响应 → 内部清单。"""
    if not isinstance(data, dict):
        raise ValueError("GitHub 返回的不是 JSON 对象")
    if not data.get("tag_name"):
        raise ValueError("不是 GitHub release 的响应（缺少 tag_name，可能被限流或仓库没有 release）")

    assets = data.get("assets") or []
    pkg = next((a for a in assets
                if str(a.get("name", "")).endswith((".tar.gz", ".tgz"))), None)
    if not pkg:
        raise ValueError("这个 release 里没有 .tar.gz 资产")
    sum_file = next((a for a in assets
                     if str(a.get("name", "")).endswith(".sha256")), None)
    return {"version": str(data["tag_name"]).lstrip("vV"),
            "url": pkg.get("browser_download_url") or pkg.get("url"),
            "sha256": "",                       # 有 .sha256 资产时在 apply 里下载校验
            "notes": str(data.get("body") or "")[:4000],
            "source": "github",
            "sha_file": (sum_file or {}).get("browser_download_url") or ""}


def check():
    """查 GitHub 上的最新版本。不抛「已是最新」这种异常，结果放 has_update。"""
    try:
        raw = _get(release_api())
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise ValueError("GitHub 上找不到 release（仓库还没发版，或者不是公开仓库）")
        if e.code in (403, 429):
            raise ValueError("GitHub API 限流了，过一会儿再试")
        raise
    try:
        data = json.loads(raw)
    except Exception:
        raise ValueError("GitHub 返回的不是 JSON（检查网络，或 API 被限流）")
    m = _manifest(data)
    m["sha256"] = m.get("sha256") or ""
    m["current"] = __version__
    m["has_update"] = is_newer(m["version"])
    return m


# ---------------- 安装 ----------------
def _find_pkg_root(stage):
    """发布包可能带一层目录：找含 app/main.py 的那个根。"""
    cands = [stage, os.path.join(stage, PKG)]
    for name in sorted(os.listdir(stage)):
        cands.append(os.path.join(stage, name))
        cands.append(os.path.join(stage, name, PKG))
    for c in cands:
        if os.path.isfile(os.path.join(c, PKG, "main.py")) or \
           (os.path.basename(c) == PKG and os.path.isfile(os.path.join(c, "main.py"))):
            return c if os.path.basename(c) != PKG else os.path.dirname(c)
    raise ValueError("包里没找到 app/main.py，不是有效的发布包")


def _sync_tree(src, dst):
    """用 src 覆盖 dst：多出来的文件删掉，__pycache__ 清掉（避免旧字节码）。"""
    keep = set()
    for root, _dirs, files in os.walk(src):
        rel = os.path.relpath(root, src)
        target = dst if rel == "." else os.path.join(dst, rel)
        os.makedirs(target, exist_ok=True)
        for f in files:
            keep.add(os.path.normpath(os.path.join(rel, f)))
            shutil.copy2(os.path.join(root, f), os.path.join(target, f))
    for root, dirs, files in os.walk(dst, topdown=False):
        if "__pycache__" in os.path.basename(root):
            shutil.rmtree(root, ignore_errors=True)
            continue
        rel = os.path.relpath(root, dst)
        for f in files:
            if os.path.normpath(os.path.join(rel, f)) not in keep:
                try:
                    os.remove(os.path.join(root, f))
                except OSError:
                    pass
        if rel != "." and not os.listdir(root):
            try:
                os.rmdir(root)
            except OSError:
                pass


def _last_path():
    return os.path.join(WORK, "last.json")


def last_update():
    try:
        with open(_last_path(), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def apply(manifest):
    """下载并安装。成功返回 {from,to,backup}，失败抛异常且不动现有代码。"""
    url = manifest.get("url")
    if not url:
        raise ValueError("没有下载地址")
    _github_url(url)

    os.makedirs(WORK, exist_ok=True)
    pkg_path = os.path.join(WORK, "pkg.tar.gz")
    _set_progress(5, "准备下载", active=True)
    try:
        _set_progress(10, "正在下载")
        _download(url, pkg_path)
        _set_progress(71, "正在校验")

        want = (manifest.get("sha256") or "").lower()
        if not want and manifest.get("sha_file"):
            try:
                want = _get(_github_url(manifest["sha_file"]), timeout=20,
                            limit=4096).decode().split()[0].lower()
            except Exception:
                want = ""
        got = _sha256_file(pkg_path)
        if want and want != got:
            raise ValueError("校验失败：期望 %s…，实际 %s…" % (want[:12], got[:12]))

        _set_progress(78, "正在解压")
        stage = tempfile.mkdtemp(prefix="stage-", dir=WORK)
        try:
            with tarfile.open(pkg_path) as tf:
                # filter="data" 会拒绝绝对路径和 .. 穿越，3.12 起支持
                tf.extractall(stage, filter="data")
            root = _find_pkg_root(stage)

            _set_progress(84, "正在备份当前版本")
            # 备份现有代码，失败要能退回去
            old = os.path.join(APP_ROOT, PKG)
            bk = os.path.join(WORK, "backup", time.strftime("%Y%m%d-%H%M%S"))
            os.makedirs(bk, exist_ok=True)
            shutil.copytree(old, os.path.join(bk, PKG), symlinks=True,
                            ignore=shutil.ignore_patterns("__pycache__"))

            _set_progress(92, "正在写入新版本")
            new = os.path.join(root, PKG) if os.path.isdir(os.path.join(root, PKG)) else root
            _sync_tree(new, old)
        finally:
            shutil.rmtree(stage, ignore_errors=True)

        _set_progress(97, "正在记录版本")
        info = {"from": __version__, "to": manifest.get("version") or "",
                "at": int(time.time()), "backup": bk,
                "sha256": got, "source": manifest.get("source") or ""}
        try:
            with open(_last_path(), "w", encoding="utf-8") as f:
                json.dump(info, f, ensure_ascii=False, indent=2)
        except OSError:
            pass
        _set_progress(100, "完成，正在重启")
        return info
    except Exception as exc:
        _set_progress(0, "升级失败", error=str(exc)[:200])
        raise


def rollback():
    info = last_update()
    bk = info.get("backup") or ""
    src = os.path.join(bk, PKG)
    if not bk or not os.path.isdir(src):
        raise ValueError("没有可用的备份，无法回滚")
    _set_progress(10, "正在找回备份", active=True)
    try:
        _set_progress(55, "正在写回旧版本")
        _sync_tree(src, os.path.join(APP_ROOT, PKG))
        info = {"from": info.get("to") or "", "to": info.get("from") or __version__,
                "at": int(time.time()), "backup": ""}
        _set_progress(95, "正在记录版本")
        try:
            with open(_last_path(), "w", encoding="utf-8") as f:
                json.dump(info, f, ensure_ascii=False, indent=2)
        except OSError:
            pass
        _set_progress(100, "完成，正在重启")
        return info
    except Exception as exc:
        _set_progress(0, "回滚失败", error=str(exc)[:200])
        raise


# ---------------- 重启 ----------------
def in_docker():
    return os.path.exists("/.dockerenv")


def restart(delay=1.0):
    """装完再重启：容器里直接退出让 restart 策略拉起，本机跑就另起一个进程再退出。"""
    if os.environ.get("XIAOHUB_NO_RESTART"):
        return "skipped"

    def _go():
        time.sleep(delay)
        if in_docker():
            sys.stdout.flush()
            os._exit(0)                 # 交给 restart: unless-stopped
        # 本机跑不能用 execv 顶替自己：旧映像还占着监听端口（fd 不随 execv 关闭），
        # 新进程 bind 会失败。改成另起一个进程——socket 默认不可继承——再让当前进程退出。
        try:
            sys.stdout.flush()
            subprocess.Popen([sys.executable, "-m", "app.main"], cwd=APP_ROOT,
                             close_fds=True, start_new_session=True)
        except Exception:
            os._exit(1)
        os._exit(0)

    threading.Thread(target=_go, daemon=True, name="restart").start()
    return "scheduled"
