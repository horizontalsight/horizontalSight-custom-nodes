# -*- coding: utf-8 -*-
"""civitai_db 面板的独立开发服务器（只用 Python 标准库）。

不启动 ComfyUI 也能打开 ``/db/`` 面板：前端文件、``service`` 层、任务队列
与 ComfyUI 内完全一致，区别只是把 aiohttp 路由换成了 ``http.server``。

用法（任意解释器都行，只要它是 3.9+）::

    python -m civitai_db.devserver --port 8099
    python civitai_db\\devserver.py --port 8099

常用参数::

    --comfy-root  <路径>   显式指定 ComfyUI 根目录（默认从插件位置推断）
    --host        127.0.0.1
    --no-browser           不自动打开浏览器
    --verbose              打印每个请求

注意：

* 默认只监听 127.0.0.1，不需要也不建议对外开放；
* 与正在运行的 ComfyUI 共用同一份 ``model_db.json`` / ``hash_cache.json``：
  只读浏览是安全的，但不要两边同时跑「扫描 / 查询」这类会写库的任务；
* 「视频转 PNG」需要 PyAV，解释器里没有 av 时该任务会明确报错。
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import subprocess
import sys
import threading
import traceback
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

if __package__ in (None, ""):  # 允许 python civitai_db/devserver.py 直接跑
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from civitai_db import core, service, video_tools
else:
    from . import core, service, video_tools

MODULE_DIR = os.path.dirname(os.path.abspath(__file__))
UI_DIR = os.path.join(MODULE_DIR, "ui")

# 与 api.py 的 /db/jobs 白名单保持一致
ACTIONS = {
    "scan", "verify", "hash_inc", "hash_full", "query_new", "query_not_found",
    "query_failed", "query_selected", "inject", "workflow_strip",
    "workflow_swap", "video_to_png", "assets",
}

CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".png": "image/png",
    ".svg": "image/svg+xml",
}


def _exts_for(accept):
    return video_tools.VIDEO_EXTS if accept == "video" else (".png",)


# 指定浏览器时按名字找常见安装位置；也可以直接给 exe 的完整路径
BROWSER_CANDIDATES = {
    "edge": (
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ),
    "chrome": (
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
    ),
    "chromium": (
        r"C:\Program Files\Chromium\Application\chrome.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Chromium\Application\chrome.exe"),
    ),
    "firefox": (
        r"C:\Program Files\Mozilla Firefox\firefox.exe",
        r"C:\Program Files (x86)\Mozilla Firefox\firefox.exe",
    ),
    "brave": (
        r"C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe",
        os.path.expandvars(
            r"%LOCALAPPDATA%\BraveSoftware\Brave-Browser\Application\brave.exe"),
    ),
}


def find_browser(spec):
    """把名字或路径解析成可执行文件；找不到返回空串。"""
    spec = (spec or "").strip().strip('"')
    if not spec:
        return ""
    if os.path.isfile(spec):
        return os.path.abspath(spec)
    for path in BROWSER_CANDIDATES.get(spec.lower(), ()):
        if os.path.isfile(path):
            return path
    return ""


def open_panel(url, spec=""):
    """用指定浏览器打开面板；返回实际使用的浏览器描述，失败返回空串。"""
    if not spec:
        try:
            webbrowser.open(url)
            return "系统默认浏览器"
        except Exception:
            return ""
    exe = find_browser(spec)
    if exe:
        try:
            if exe.lower().endswith((".bat", ".cmd")):
                subprocess.Popen(["cmd", "/c", exe, url])
            else:
                subprocess.Popen([exe, url])
            return exe
        except Exception:
            return ""
    # 最后再试一次 Python 自己注册过的浏览器名（如 windows-default）
    try:
        webbrowser.get(spec).open(url)
        return spec
    except Exception:
        return ""


class Handler(BaseHTTPRequestHandler):
    server_version = "civitai-db-dev/1.0"
    protocol_version = "HTTP/1.1"

    # ------------------------------------------------------------------
    # 基础输出
    # ------------------------------------------------------------------
    def log_message(self, fmt, *args):  # noqa: A003 - 覆盖父类
        if getattr(self.server, "verbose", False):
            sys.stderr.write("[%s] %s\n" % (self.address_string(), fmt % args))

    def _send(self, status, body, content_type, cache="no-store"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _json(self, data, status=200):
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self._send(status, raw, "application/json; charset=utf-8")

    def _error(self, message, status=400):
        self._json({"ok": False, "error": str(message)}, status)

    def _redirect(self, target):
        self.send_response(302)
        self.send_header("Location", target)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _body(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return {}
        if length <= 0:
            return {}
        if length > 8 * 1024 * 1024:
            raise ValueError("请求体过大")
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8-sig"))
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}

    def _svc(self):
        return self.server.service

    # ------------------------------------------------------------------
    # 路由
    # ------------------------------------------------------------------
    def do_GET(self):
        self._dispatch("GET")

    def do_HEAD(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_PUT(self):
        self._dispatch("PUT")

    def do_DELETE(self):
        self._dispatch("DELETE")

    def _dispatch(self, method):
        try:
            self._route(method)
        except Exception as exc:  # 兜底，避免开发服务器直接断连
            traceback.print_exc()
            try:
                self._error("{}: {}".format(type(exc).__name__, exc), 500)
            except Exception:
                pass

    def _route(self, method):
        path, _, query = self.path.partition("?")
        path = urllib.parse.unquote(path)
        query = urllib.parse.parse_qs(query)
        svc = self._svc()

        if path in ("/db", "/db/"):
            return self._index()
        if path == "/favicon.ico":
            return self._send(204, b"", "image/x-icon")
        if path.startswith("/db/static/"):
            return self._static(path[len("/db/static/"):])
        if path.startswith("/civitai-db"):
            tail = path[len("/civitai-db"):].lstrip("/")
            target = "/db/" + tail
            if query:
                target += "?" + urllib.parse.urlencode(query, doseq=True)
            return self._redirect(target)

        if path == "/db/ping":
            return self._json({"ok": True, "name": "civitai_db", "dev": True})
        if path == "/db/state":
            return self._json({"ok": True, "state": svc.snapshot()})
        if path == "/db/entries":
            return self._json({"ok": True, "rows": svc.database.entries(),
                               "stats": svc.database.stats()})
        if path == "/db/health":
            return self._json({"ok": True, "issues": svc.database.health()})
        if path == "/db/lookup":
            model = (query.get("model") or [""])[0]
            auto_hash = (query.get("auto_hash") or ["0"])[0] in ("1", "true", "yes")
            allow_network = (query.get("allow_network") or ["0"])[0] in ("1", "true", "yes")
            return self._json({"ok": True, "result": svc.lookup(
                model, auto_hash=auto_hash, allow_network=allow_network)})
        if path == "/db/browse":
            return self._browse(query)
        if path == "/db/config":
            if method == "GET":
                return self._json({"ok": True, "config": svc.config.data})
            body = self._body()
            config = body.get("config", body)
            if not isinstance(config, dict):
                return self._error("config 必须是 JSON 对象")
            svc.config.update(config)
            svc.database.reload(force=True)
            return self._json({"ok": True, "config": svc.config.data})
        if path == "/db/reveal":
            body = self._body()
            return self._reveal(body.get("path") or "")
        if path == "/db/jobs":
            if method != "POST":
                return self._error("方法不允许", 405)
            body = self._body()
            action = body.get("action")
            if action not in ACTIONS:
                return self._error("未知动作：{}".format(action))
            try:
                job_id = svc.jobs.start(action, body.get("params") or {})
            except Exception as exc:
                return self._error(exc, 409)
            return self._json({"ok": True, "job_id": job_id})
        if path.startswith("/db/jobs/"):
            return self._job(path[len("/db/jobs/"):], method)
        if path.startswith("/db/entry/"):
            return self._entry(path[len("/db/entry/"):], method)

        return self._error("未知接口：{}".format(path), 404)

    # ------------------------------------------------------------------
    # 具体接口
    # ------------------------------------------------------------------
    def _index(self):
        target = os.path.join(UI_DIR, "index.html")
        if not os.path.isfile(target):
            return self._error("面板文件不存在：{}".format(target), 404)
        with open(target, "rb") as handle:
            return self._send(200, handle.read(), CONTENT_TYPES[".html"])

    def _static(self, rel):
        rel = urllib.parse.unquote(rel).replace("\\", "/")
        root = os.path.abspath(UI_DIR)
        target = os.path.abspath(os.path.join(root, *[p for p in rel.split("/") if p]))
        if not (target == root or target.startswith(root + os.sep)):
            return self._error("路径越界", 403)
        if not os.path.isfile(target):
            return self._error("文件不存在", 404)
        ext = os.path.splitext(target)[1].lower()
        ctype = CONTENT_TYPES.get(ext) or mimetypes.guess_type(target)[0] \
            or "application/octet-stream"
        with open(target, "rb") as handle:
            return self._send(200, handle.read(), ctype)

    def _browse(self, query):
        path = (query.get("path") or [""])[0] or os.path.expanduser("~")
        path = os.path.abspath(path)
        if not os.path.isdir(path):
            return self._error("目录不存在：{}".format(path), 404)
        try:
            names = sorted(os.listdir(path), key=lambda n: n.lower())
        except OSError as exc:
            return self._error(exc)
        dirs = [n for n in names if os.path.isdir(os.path.join(path, n))]
        files = []
        if (query.get("files") or ["0"])[0] in ("1", "true", "yes"):
            exts = _exts_for((query.get("accept") or ["png"])[0].lower())
            files = [n for n in names
                     if os.path.isfile(os.path.join(path, n))
                     and n.lower().endswith(exts)]
        parent = os.path.dirname(path)
        return self._json({
            "ok": True, "path": path,
            "parent": parent if parent and parent != path else "",
            "dirs": dirs, "files": files,
        })

    def _reveal(self, path):
        target = os.path.abspath(path or "")
        if not target or not os.path.exists(target):
            return self._error("路径不存在", 404)
        folder = target if os.path.isdir(target) else os.path.dirname(target)
        try:
            if os.name == "nt":
                os.startfile(folder)  # noqa: S606
            else:
                import subprocess
                subprocess.Popen(["xdg-open", folder])
        except Exception as exc:
            return self._error(exc)
        return self._json({"ok": True, "path": folder})

    def _job(self, rest, method):
        svc = self._svc()
        job_id, _, suffix = rest.partition("/")
        job = svc.jobs.snapshot()
        if not job or job["id"] != job_id:
            return self._error("任务不存在或已结束", 404)
        if suffix in ("cancel",):
            if method != "POST":
                return self._error("方法不允许", 405)
            svc.jobs.cancel()
            return self._json({"ok": True})
        if method != "GET":
            return self._error("方法不允许", 405)
        return self._json({"ok": True, "job": job})

    def _entry(self, rest, method):
        svc = self._svc()
        av = rest
        if method == "GET":
            entry = svc.database.get_entry(av)
            if entry is None:
                return self._error("记录不存在", 404)
            return self._json({"ok": True, "key": av, "entry": entry})
        if method == "PUT":
            body = self._body()
            try:
                saved = svc.database.put_entry(av, body.get("entry", body))
            except (ValueError, core.DBError) as exc:
                return self._error(exc)
            return self._json({"ok": True, "key": av, "entry": saved})
        if method == "DELETE":
            try:
                removed = svc.database.delete_entry(av)
            except core.DBError as exc:
                return self._error(exc)
            if not removed:
                return self._error("记录不存在", 404)
            return self._json({"ok": True, "key": av})
        return self._error("方法不允许", 405)


class DevServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, handler, svc, verbose=False):
        self.service = svc
        self.verbose = verbose
        super().__init__(address, handler)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="civitai_db 面板独立服务器（不需要启动 ComfyUI）")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8099)
    parser.add_argument("--comfy-root", default="", help="ComfyUI 根目录")
    parser.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")
    parser.add_argument(
        "--browser", default=os.environ.get("CIVITAI_DB_BROWSER", ""),
        help="指定浏览器：edge / chrome / chromium / firefox / brave，"
             "或 exe 完整路径；默认系统默认（也可用环境变量 CIVITAI_DB_BROWSER）")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)

    sys.dont_write_bytecode = True  # 别往插件目录里写 __pycache__
    try:
        sys.stdout.reconfigure(line_buffering=True)  # 双击启动时立刻看到横幅
    except Exception:
        pass

    root = args.comfy_root.strip() or service.detect_comfyui_root()
    if root and os.path.isdir(root) and root not in sys.path:
        sys.path.insert(0, root)

    svc = service.CivitaiService()
    if args.comfy_root.strip():
        svc.config.data["comfyui_root"] = os.path.abspath(args.comfy_root.strip())

    try:
        stats = svc.database.stats()
        entries = stats.get("total", 0)
    except Exception:
        entries = 0

    try:
        import av  # noqa: F401
        video_ok = "可用（av {}）".format(getattr(av, "__version__", "?"))
    except Exception:
        video_ok = "不可用：当前解释器没有 PyAV（pip install av 后可用）"

    httpd = DevServer((args.host, args.port), Handler, svc, verbose=args.verbose)
    url = "http://{}:{}/db/".format(
        "127.0.0.1" if args.host in ("0.0.0.0", "") else args.host, args.port)

    print("civitai_db 面板 : {}".format(url))
    print("解释器          : {}".format(sys.executable))
    print("ComfyUI 根目录  : {}".format(svc.config.comfyui_root or "（未找到）"))
    print("模型库          : {} 条".format(entries))
    print("视频转 PNG      : {}".format(video_ok))
    if not args.no_browser:
        def _open_browser():
            used = open_panel(url, args.browser)
            if used:
                print("浏览器          : {}".format(used))
            else:
                print("浏览器          : 打开失败（{}），请手动访问上面的地址；"
                      "可用 --browser edge/chrome/firefox/brave 或 exe 路径"
                      .format(args.browser or "系统默认"))

        threading.Timer(0.6, _open_browser).start()
    if args.host not in ("127.0.0.1", "localhost", "::1"):
        print("警告：当前监听 {}，面板没有鉴权，请勿暴露到公网".format(args.host))
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
