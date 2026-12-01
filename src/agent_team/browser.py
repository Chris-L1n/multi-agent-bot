"""A real browser for the reviewer, with nothing to download.

Windows ships Microsoft Edge; Chrome works too. We start it headless and drive it over its built-in DevTools
protocol with a small standard-library WebSocket client. Project files are served over a read-only local
HTTP server, so pages behave as they do for a user (no file:// restrictions) and the reviewer cannot change
project files through the browser. `multi-agent-bot browser-mcp --root <project>` exposes it as MCP tools.
"""
import base64
import ctypes
import functools
import http.server
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
TEXT_LIMIT = 6000


def find_browser():
    """Edge or Chrome on this machine (AGENT_TEAM_BROWSER overrides)."""
    env = os.environ.get("AGENT_TEAM_BROWSER")
    local = os.environ.get("LOCALAPPDATA", "")
    candidates = [env] if env else []
    for base in (os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
                 os.environ.get("ProgramFiles", r"C:\Program Files"), local):
        if base:
            candidates += [os.path.join(base, "Microsoft", "Edge", "Application", "msedge.exe"),
                           os.path.join(base, "Google", "Chrome", "Application", "chrome.exe")]
    candidates += [shutil.which(n) for n in ("msedge", "chrome", "google-chrome", "chromium")]
    return next((c for c in candidates if c and os.path.isfile(c)), None)


# ---- minimal WebSocket client (RFC 6455; client frames are masked) --------------------------------------

class _WebSocket:
    def __init__(self, url, timeout=30):
        parsed = urllib.parse.urlparse(url)
        self.sock = socket.create_connection((parsed.hostname, parsed.port), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        path = parsed.path + (("?" + parsed.query) if parsed.query else "")
        self.sock.sendall((f"GET {path} HTTP/1.1\r\nHost: {parsed.hostname}:{parsed.port}\r\nUpgrade: websocket\r\n"
                           f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("browser closed the DevTools connection")
            head += chunk
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            raise ConnectionError("DevTools refused the connection: " + head.split(b"\r\n", 1)[0].decode(errors="replace"))
        self.buffer = head.split(b"\r\n\r\n", 1)[1]

    def _exact(self, n):
        while len(self.buffer) < n:
            chunk = self.sock.recv(max(65536, n - len(self.buffer)))
            if not chunk:
                raise ConnectionError("browser closed the DevTools connection")
            self.buffer += chunk
        data, self.buffer = self.buffer[:n], self.buffer[n:]
        return data

    def _frame(self, opcode, payload):
        mask = os.urandom(4)
        n = len(payload)
        head = bytes([0x80 | opcode])
        if n < 126:
            head += bytes([0x80 | n])
        elif n < 65536:
            head += bytes([0x80 | 126]) + n.to_bytes(2, "big")
        else:
            head += bytes([0x80 | 127]) + n.to_bytes(8, "big")
        self.sock.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    def send(self, text):
        self._frame(0x1, text.encode("utf-8"))

    def recv(self, timeout=None):
        """Next text message, or None when `timeout` passes with nothing to read."""
        self.sock.settimeout(timeout)
        parts = []
        while True:
            try:
                b1, b2 = self._exact(2)
            except socket.timeout:
                if parts:
                    raise
                return None
            self.sock.settimeout(30)
            n = b2 & 0x7F
            if n == 126:
                n = int.from_bytes(self._exact(2), "big")
            elif n == 127:
                n = int.from_bytes(self._exact(8), "big")
            payload = self._exact(n)
            opcode = b1 & 0x0F
            if opcode == 0x8:
                raise ConnectionError("browser closed the DevTools connection")
            if opcode == 0x9:
                self._frame(0xA, payload)
                continue
            if opcode in (0x1, 0x2, 0x0):
                parts.append(payload)
                if b1 & 0x80:
                    return b"".join(parts).decode("utf-8", "replace")

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


# ---- keep the browser tied to us: a Windows job object kills it when this process ends ---------------
# msedge.exe is a launcher that starts the real browser and exits at once, so we put OUR process in the job:
# everything we start inherits it, and when we exit (even killed) the OS closes the job and the browser.

_JOB = None


def _contain_self():
    global _JOB
    if _JOB is None and os.name == "nt":
        _JOB = _kill_with_us(os.getpid()) or False


def _kill_with_us(pid):
    if os.name != "nt":
        return None
    try:
        kernel = ctypes.windll.kernel32
        kernel.CreateJobObjectW.restype = ctypes.c_void_p
        job = kernel.CreateJobObjectW(None, None)

        class Limits(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                        ("LimitFlags", ctypes.c_uint32), ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", ctypes.c_uint32),
                        ("Affinity", ctypes.c_size_t), ("PriorityClass", ctypes.c_uint32),
                        ("SchedulingClass", ctypes.c_uint32)]

        class Extended(ctypes.Structure):
            _fields_ = [("Basic", Limits), ("Io", ctypes.c_uint64 * 6), ("ProcessMemoryLimit", ctypes.c_size_t),
                        ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                        ("PeakJobMemoryUsed", ctypes.c_size_t)]
        info = Extended()
        info.Basic.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        kernel.SetInformationJobObject(ctypes.c_void_p(job), 9, ctypes.byref(info), ctypes.sizeof(info))
        kernel.OpenProcess.restype = ctypes.c_void_p
        handle = kernel.OpenProcess(0x0001 | 0x0100, False, pid)  # PROCESS_TERMINATE | PROCESS_SET_QUOTA
        kernel.AssignProcessToJobObject(ctypes.c_void_p(job), ctypes.c_void_p(handle))
        kernel.CloseHandle(ctypes.c_void_p(handle))
        return job  # Kept open for our lifetime; the OS closes it (and the browser) when we exit.
    except (OSError, AttributeError):
        return None


def _sweep_old(hours=6):
    """Remove our temporary profiles and screenshots left by a browser that was killed before cleanup."""
    cutoff = time.time() - hours * 3600
    for prefix in ("agent-team-browser-", "agent-team-shots-"):
        for path in Path(tempfile.gettempdir()).glob(prefix + "*"):
            try:
                if path.is_dir() and path.stat().st_mtime < cutoff:
                    shutil.rmtree(path, ignore_errors=True)
            except OSError:
                pass


class _QuietFiles(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        super().end_headers()


KEYS = {"Enter": (13, "\r"), "Tab": (9, ""), "Backspace": (8, ""), "Delete": (46, ""), "Escape": (27, ""),
        "ArrowLeft": (37, ""), "ArrowUp": (38, ""), "ArrowRight": (39, ""), "ArrowDown": (40, ""),
        "Home": (36, ""), "End": (35, ""), "PageUp": (33, ""), "PageDown": (34, ""), "Space": (32, " ")}


class Browser:
    def __init__(self, root, width=1280, height=900):
        exe = find_browser()
        if not exe:
            raise RuntimeError("no Microsoft Edge or Google Chrome found; set AGENT_TEAM_BROWSER to a browser exe.")
        self.root = Path(root).resolve()
        _sweep_old()
        self.profile = tempfile.mkdtemp(prefix="agent-team-browser-")
        self.shots = Path(tempfile.mkdtemp(prefix="agent-team-shots-"))
        self.browser_pid = None
        _contain_self()
        self.proc = subprocess.Popen([exe, "--headless=new", "--remote-debugging-port=0", f"--user-data-dir={self.profile}",
                                      "--no-first-run", "--no-default-browser-check", "--disable-extensions",
                                      "--disable-sync", f"--window-size={width},{height}", "about:blank"],
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                     creationflags=NO_WINDOW)
        port_file = Path(self.profile) / "DevToolsActivePort"
        deadline = time.monotonic() + 30
        while not port_file.is_file() or not port_file.read_text().strip():
            if time.monotonic() > deadline:
                self.close()
                raise RuntimeError("the browser did not start")
            time.sleep(0.1)
        port = int(port_file.read_text().split()[0])
        pages = []
        while not pages and time.monotonic() < deadline:
            pages = [t for t in json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=10).read())
                     if t.get("type") == "page"]
            time.sleep(0.1)
        self.ws = _WebSocket(pages[0]["webSocketDebuggerUrl"])
        self.next_id, self.console, self.loaded = 0, [], False
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(_QuietFiles, directory=str(self.root)))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        for method in ("Page.enable", "Runtime.enable", "Log.enable"):
            self.call(method)
        try:
            info = self.call("SystemInfo.getProcessInfo", timeout=10)
            self.browser_pid = next((p["id"] for p in info.get("processInfo") or [] if p.get("type") == "browser"), None)
        except (RuntimeError, TimeoutError):
            pass
        self.viewport(width, height)

    # -- protocol --

    def _event(self, message):
        method, params = message.get("method"), message.get("params") or {}
        if method == "Runtime.consoleAPICalled":
            text = " ".join(str(a.get("value", a.get("description", ""))) for a in params.get("args") or [])
            self.console.append(f"console.{params.get('type')}: {text}"[:500])
        elif method == "Runtime.exceptionThrown":
            details = params.get("exceptionDetails") or {}
            text = (details.get("exception") or {}).get("description") or details.get("text")
            self.console.append(f"uncaught exception: {text}"[:800])
        elif method == "Log.entryAdded":
            entry = params.get("entry") or {}
            if entry.get("level") in ("error", "warning") and not str(entry.get("url", "")).endswith("/favicon.ico"):
                self.console.append(f"{entry.get('source')} {entry.get('level')}: {entry.get('text')} {entry.get('url', '')}"[:500])
        elif method == "Page.javascriptDialogOpening":
            self.console.append(f"dialog {params.get('type')}: {params.get('message')} (accepted)")
            self.next_id += 1
            self.ws.send(json.dumps({"id": self.next_id, "method": "Page.handleJavaScriptDialog",
                                     "params": {"accept": True}}))
        elif method == "Page.loadEventFired":
            self.loaded = True

    def call(self, method, params=None, timeout=30):
        self.next_id += 1
        mine = self.next_id
        self.ws.send(json.dumps({"id": mine, "method": method, "params": params or {}}))
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError(f"{method} timed out")
            raw = self.ws.recv(timeout=left)
            if raw is None:
                continue
            message = json.loads(raw)
            if message.get("id") == mine:
                if "error" in message:
                    raise RuntimeError(f"{method}: {message['error'].get('message')}")
                return message.get("result") or {}
            if "method" in message:
                self._event(message)

    def settle(self, seconds=0.3):
        """Let the page react (timers, re-renders) and collect its events."""
        deadline = time.monotonic() + seconds
        while (left := deadline - time.monotonic()) > 0:
            raw = self.ws.recv(timeout=left)
            if raw:
                message = json.loads(raw)
                if "method" in message:
                    self._event(message)

    def js(self, expression):
        result = self.call("Runtime.evaluate", {"expression": expression, "returnByValue": True, "awaitPromise": True,
                                                "userGesture": True})
        if result.get("exceptionDetails"):
            details = result["exceptionDetails"]
            raise RuntimeError("JavaScript error: " + ((details.get("exception") or {}).get("description") or details.get("text") or "?"))
        return (result.get("result") or {}).get("value")

    def drain_console(self):
        out, self.console = self.console, []
        return out

    # -- actions --

    def url_for(self, target):
        if "://" in target or target.startswith(("about:", "data:")):
            return target
        path = Path(target)
        path = (path if path.is_absolute() else self.root / path).resolve()
        if not path.is_relative_to(self.root):
            raise ValueError("only files inside the project can be opened by path; use an http:// URL otherwise.")
        if not path.exists():
            raise ValueError(f"no such file in the project: {target}")
        rel = path.relative_to(self.root).as_posix()
        return f"http://127.0.0.1:{self.server.server_port}/{urllib.parse.quote(rel)}"

    def open(self, target):
        url = self.url_for(target)
        self.loaded = False
        self.call("Page.navigate", {"url": url})
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            self.settle(0.2)
            if self.loaded or self.js("document.readyState") == "complete":
                break
        self.settle(0.3)
        return self.summary()

    def summary(self):
        info = self.js("({url: location.href, title: document.title, text: (document.body ? document.body.innerText : '')})")
        info["text"] = (info.get("text") or "")[:TEXT_LIMIT]
        info["console"] = self.drain_console()
        return info

    _FIND = """(function(sel, text){
      let el = null;
      if (sel) el = document.querySelector(sel);
      if (!el && text) {
        const want = text.trim();
        const pool = [...document.querySelectorAll('button,a,[role=button],input[type=button],input[type=submit],label,summary,option,li,td,th,span,div,p')];
        const label = e => (e.innerText || e.value || e.getAttribute('aria-label') || '').trim();
        el = pool.find(e => label(e) === want) || pool.find(e => label(e).includes(want));
      }
      if (!el) return null;
      el.scrollIntoView({block: 'center', inline: 'center'});
      const r = el.getBoundingClientRect();
      return {x: r.left + r.width / 2, y: r.top + r.height / 2, w: r.width, h: r.height,
              tag: el.tagName.toLowerCase(), id: el.id, text: (el.innerText || el.value || '').trim().slice(0, 80),
              disabled: !!el.disabled};
    })(%s, %s)"""

    def locate(self, selector=None, text=None):
        found = self.js(self._FIND % (json.dumps(selector), json.dumps(text)))
        if not found:
            raise ValueError(f"no element matches {selector or text!r}")
        return found

    def click(self, selector=None, text=None):
        """A real mouse click at the element's centre, as a user would."""
        el = self.locate(selector, text)
        for kind in ("mouseMoved", "mousePressed", "mouseReleased"):
            params = {"type": kind, "x": el["x"], "y": el["y"]}
            if kind != "mouseMoved":
                params.update(button="left", clickCount=1)
            self.call("Input.dispatchMouseEvent", params)
        self.settle()
        return {"clicked": {k: el[k] for k in ("tag", "id", "text", "disabled")}, "console": self.drain_console()}

    def type(self, selector, text, clear=True):
        """Focus a field and type key by key (keydown/input/keyup fire as for a user)."""
        self.click(selector)
        find = "document.querySelector(" + json.dumps(selector) + ")"
        if clear:
            self.js("(function(){const e=" + find + "; if (e && 'value' in e) {e.value=''; "
                    "e.dispatchEvent(new Event('input', {bubbles: true}));}})()")
        for ch in text:
            self.call("Input.dispatchKeyEvent", {"type": "keyDown", "text": ch, "key": ch, "unmodifiedText": ch})
            self.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": ch})
        self.settle()
        value = self.js("(function(){const e=" + find + "; return e ? (e.value ?? e.innerText) : null})()")
        return {"value": value, "console": self.drain_console()}

    def press(self, key, selector=None):
        if selector:
            self.click(selector)
        code, text = KEYS.get(key, (0, key if len(key) == 1 else ""))
        down = {"type": "keyDown" if text else "rawKeyDown", "key": " " if key == "Space" else key,
                "windowsVirtualKeyCode": code, "nativeVirtualKeyCode": code}
        if text:
            down["text"] = text
        self.call("Input.dispatchKeyEvent", down)
        self.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": down["key"], "windowsVirtualKeyCode": code,
                                             "nativeVirtualKeyCode": code})
        self.settle()
        focused = self.js("(function(){const e=document.activeElement; return e ? {tag: e.tagName.toLowerCase(), "
                          "id: e.id, value: (e.value ?? '').toString().slice(0, 80)} : null})()")
        return {"focused": focused, "console": self.drain_console()}

    def text(self, selector=None):
        find = ("document.querySelector(" + json.dumps(selector) + ")") if selector else "document.body"
        value = self.js("(function(){const e=" + find + "; return e ? e.innerText : null})()")
        if value is None:
            raise ValueError(f"no element matches {selector!r}")
        return {"text": value[:TEXT_LIMIT], "truncated": len(value) > TEXT_LIMIT}

    def viewport(self, width, height, mobile=False):
        self.call("Emulation.setDeviceMetricsOverride", {"width": int(width), "height": int(height),
                                                         "deviceScaleFactor": 1, "mobile": bool(mobile)})
        return {"width": width, "height": height, "mobile": bool(mobile)}

    def screenshot(self, selector=None, full_page=False):
        params = {"format": "jpeg", "quality": 70}
        if selector:
            box = self.js("(function(){const e=document.querySelector(" + json.dumps(selector) + "); if (!e) return null; "
                          "e.scrollIntoView({block: 'center'}); const r=e.getBoundingClientRect(); "
                          "return {x: r.left + scrollX, y: r.top + scrollY, width: r.width, height: r.height}})()")
            if not box:
                raise ValueError(f"no element matches {selector!r}")
            params["clip"] = {**box, "scale": 1}
        elif full_page:
            params["captureBeyondViewport"] = True
            size = self.js("({w: document.documentElement.scrollWidth, h: Math.min(document.documentElement.scrollHeight, 6000)})")
            params["clip"] = {"x": 0, "y": 0, "width": size["w"], "height": size["h"], "scale": 1}
        data = self.call("Page.captureScreenshot", params)["data"]
        path = self.shots / f"shot-{int(time.time() * 1000)}.jpg"
        try:
            path.write_bytes(base64.b64decode(data))
        except OSError:
            return data, None  # The capture is available even when its temporary directory is full.
        return data, str(path)

    def close(self):
        try:
            if getattr(self, "ws", None):
                try:
                    self.call("Browser.close", timeout=5)
                except (OSError, RuntimeError, TimeoutError, ConnectionError):
                    pass
                self.ws.close()
        finally:
            if getattr(self, "server", None):
                self.server.shutdown()
            if self.proc.poll() is None:
                self.proc.kill()
            pid = getattr(self, "browser_pid", None)
            if pid and os.name == "nt":
                from . import jobs
                for _ in range(30):
                    if not jobs.alive(pid):
                        break
                    time.sleep(0.1)
                else:
                    subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True,
                                   creationflags=NO_WINDOW)
            for _ in range(20):  # The profile is locked until the browser has fully exited.
                shutil.rmtree(self.profile, ignore_errors=True)
                if not os.path.exists(self.profile):
                    break
                time.sleep(0.2)
            shutil.rmtree(self.shots, ignore_errors=True)  # The reviewer already received the images.


# ---- MCP server ---------------------------------------------------------------------------------------

def _schema(props, required=()):
    return {"type": "object", "properties": props, "required": list(required)}


S, I, B = {"type": "string"}, {"type": "integer"}, {"type": "boolean"}
TOOLS = [
    ("browser_open", "Open a page in a real headless browser (Edge/Chrome). `target` is a project file path such as "
     "index.html (served read-only over local HTTP) or an http:// URL. Returns title, visible text and console errors.",
     _schema({"target": S}, ["target"])),
    ("browser_click", "Real mouse click on an element, found by CSS `selector` or by its visible `text`.",
     _schema({"selector": S, "text": S})),
    ("browser_type", "Click a field and type into it key by key, as a user. `clear` empties it first (default true).",
     _schema({"selector": S, "text": S, "clear": B}, ["selector", "text"])),
    ("browser_press", "Press a key (Enter, Tab, Backspace, Delete, Escape, ArrowLeft/Up/Right/Down, Home, End, "
     "Space, or one character), optionally after clicking `selector`.", _schema({"key": S, "selector": S}, ["key"])),
    ("browser_text", "Visible text of the page or of one element.", _schema({"selector": S})),
    ("browser_eval", "Run JavaScript in the page and return the JSON result (to inspect state: classes, values, "
     "computed styles, storage).", _schema({"expression": S}, ["expression"])),
    ("browser_screenshot", "Screenshot of the viewport, the full page or one element; you see the image.",
     _schema({"selector": S, "full_page": B})),
    ("browser_viewport", "Set the window size (e.g. 375x812 with mobile=true to check a phone layout).",
     _schema({"width": I, "height": I, "mobile": B}, ["width", "height"])),
    ("browser_console", "Console messages, uncaught errors and dialogs since the last call.", _schema({})),
]


class _Session:
    def __init__(self, root, job_id=None, *, evidence_root=None):
        self.root, self.browser, self.job_id = root, None, job_id
        self.evidence_root = evidence_root or root

    def get(self):
        if self.browser is None:
            self.browser = Browser(self.root)
        return self.browser

    def run(self, name, a):
        b = self.get()
        if name == "browser_open":
            return b.open(a["target"])
        if name == "browser_click":
            if not a.get("selector") and not a.get("text"):
                raise ValueError("give a selector or a text")
            return b.click(a.get("selector"), a.get("text"))
        if name == "browser_type":
            return b.type(a["selector"], a["text"], a.get("clear", True) is not False)
        if name == "browser_press":
            return b.press(a["key"], a.get("selector"))
        if name == "browser_text":
            return b.text(a.get("selector"))
        if name == "browser_eval":
            return {"value": b.js(a["expression"]), "console": b.drain_console()}
        if name == "browser_screenshot":
            data, path = b.screenshot(a.get("selector"), bool(a.get("full_page")))
            if self.job_id:
                from . import evidence, jobs
                import uuid
                try:
                    jobs.load(self.evidence_root, self.job_id)
                    with jobs.transaction(self.evidence_root):
                        artifact = evidence.put(self.evidence_root, self.job_id, f'shot-{uuid.uuid4().hex}.jpg',
                                                base64.b64decode(data))
                except (OSError, ValueError, TimeoutError) as error:
                    return {'image': data, 'persisted': False, 'temporary_path': path,
                            'evidence_error': f'{type(error).__name__}: {error}'}
                return {'image': data, 'persisted': True, **artifact}
            result = {"image": data, "path": path, "temporary_path": path, "persisted": False}
            if path is None:
                result["evidence_error"] = "The temporary screenshot could not be written."
            return result
        if name == "browser_viewport":
            return b.viewport(a["width"], a["height"], a.get("mobile"))
        if name == "browser_console":
            return {"console": b.drain_console()}
        raise ValueError(f"unknown tool {name}")


def _reply(mid, result=None, error=None):
    return {"jsonrpc": "2.0", "id": mid, **({"error": error} if error else {"result": result})}


def serve(root, stdin=None, stdout=None, job_id=None, *, evidence_root=None):
    stdin, stdout = stdin or sys.stdin.buffer, stdout or sys.stdout.buffer
    session = _Session(root, job_id, evidence_root=evidence_root)
    names = {t[0] for t in TOOLS}

    def send(message):
        stdout.write(json.dumps(message, ensure_ascii=False).encode("utf-8") + b"\n")
        stdout.flush()
    try:
        for raw in stdin:
            if not raw.strip():
                continue
            try:
                m = json.loads(raw)
            except ValueError:
                continue
            method, mid = m.get("method"), m.get("id")
            if method == "initialize":
                send(_reply(mid, {"protocolVersion": (m.get("params") or {}).get("protocolVersion") or "2025-06-18",
                                  "capabilities": {"tools": {}}, "serverInfo": {"name": "agent-team-browser", "version": "1"}}))
            elif method == "tools/list":
                send(_reply(mid, {"tools": [{"name": n, "description": d, "inputSchema": s,
                                             "annotations": {"readOnlyHint": True, "openWorldHint": False}}
                                            for n, d, s in TOOLS]}))
            elif method == "tools/call":
                params = m.get("params") or {}
                name = params.get("name")
                if name not in names:
                    send(_reply(mid, error={"code": -32602, "message": f"unknown tool {name}"}))
                    continue
                try:
                    result = session.run(name, params.get("arguments") or {})
                    content = []
                    if isinstance(result, dict) and "image" in result:
                        content.append({"type": "image", "data": result.pop("image"), "mimeType": "image/jpeg"})
                    content.append({"type": "text", "text": json.dumps(result, ensure_ascii=False, separators=(",", ":"))})
                    send(_reply(mid, {"content": content}))
                except Exception as error:  # Report to the reviewer; keep serving.
                    send(_reply(mid, {"isError": True, "content": [{"type": "text", "text": f"{type(error).__name__}: {error}"}]}))
            elif method == "ping":
                send(_reply(mid, {}))
            elif mid is not None:
                send(_reply(mid, error={"code": -32601, "message": f"method not found: {method}"}))
    finally:
        if session.browser:
            session.browser.close()
