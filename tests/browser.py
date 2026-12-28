"""A real Chrome with no window, driven over its DevTools protocol, for the
end-to-end tests of the web UI: real clicks, keys, wheel and touches at real
places on the page, so a control that's covered, disabled or off its place
fails as it would for a person. Standard library only.

    with Browser() as b:
        page = b.page("http://127.0.0.1:8073/")
        page.click("#listen")

Chrome is found on PATH or at $CHROME; find() is None without one.
"""
import base64
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import tempfile
import time
import urllib.request

NAMES = ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "chrome")
MAC = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
KEYS = {"ArrowLeft": 37, "ArrowUp": 38, "ArrowRight": 39, "ArrowDown": 40,
        "Enter": 13, "Escape": 27, "Tab": 9, "Backspace": 8}


# Stops a press meant for one element from reaching another (Page.click).
GUARD = """(() => {
    if (!window.aim && !window.aimed) {
        window.aimed = true;
        for (const k of ['pointerdown', 'mousedown', 'touchstart', 'pointerup', 'mouseup', 'touchend', 'click'])
            window.addEventListener(k, ev => {
                const a = window.aim; if (!a) return;
                const t = ev.target;
                if (!a.missed && t instanceof Element && (a.e.contains(t) || t.contains(a.e))) { a.hit = true; return; }
                if (a.hit) return;
                a.missed = true; ev.preventDefault(); ev.stopImmediatePropagation();
            }, {capture: true, passive: false});
    }
    window.aim = {e: document.querySelector(%s), hit: false, missed: false}; return 0; })()"""


def find():
    env = os.environ.get("CHROME")
    if env:
        return env
    for n in NAMES:
        path = shutil.which(n)
        if path:
            return path
    return MAC if os.path.exists(MAC) else None


def missing():
    """Why the page's tests can't run here, or None: $RXD_E2E is 1 where they
    must (CI: no Chrome is then a failure) and 0 where they're left out."""
    want = os.environ.get("RXD_E2E")
    if want == "0":
        return "RXD_E2E=0"
    return None if want == "1" or find() else "no Chrome"


class Socket:
    """Just enough of a WebSocket client for DevTools on this machine."""

    def __init__(self, url):
        host, port, path = re.match(r"ws://([^:/]+):(\d+)(/.*)$", url).groups()
        self.s = socket.create_connection((host, int(port)), timeout=30)
        key = base64.b64encode(os.urandom(16)).decode()
        self.s.sendall(("GET %s HTTP/1.1\r\nHost: %s:%s\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                        "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n\r\n"
                        % (path, host, port, key)).encode())
        self.buf = b""
        while b"\r\n\r\n" not in self.buf:
            self.buf += self.more()
        head, self.buf = self.buf.split(b"\r\n\r\n", 1)
        if b" 101 " not in head.split(b"\r\n")[0]:
            raise OSError("DevTools refused: %r" % head[:80])

    def more(self):
        d = self.s.recv(1 << 16)
        if not d:
            raise OSError("Chrome went away")
        return d

    def take(self, n):
        while len(self.buf) < n:
            self.buf += self.more()
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def send(self, text, op=1):
        d = text.encode() if isinstance(text, str) else text
        n = len(d)
        head = bytes([0x80 | op]) + (bytes([0x80 | n]) if n < 126 else
                                     bytes([0xFE]) + struct.pack(">H", n) if n < 65536 else
                                     bytes([0xFF]) + struct.pack(">Q", n))
        self.s.sendall(head + b"\0\0\0\0" + d)   # masked with zeros: the same bytes

    def recv(self):
        out = b""
        while True:
            a, b = self.take(2)
            n = b & 127
            if n == 126:
                n = struct.unpack(">H", self.take(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self.take(8))[0]
            d = self.take(n)
            if a & 15 == 9:
                self.send(d, 10)
            elif a & 15 == 8:
                raise OSError("Chrome closed the page")
            elif a & 15 in (0, 1, 2):
                out += d
                if a & 128:
                    return out.decode()

    def close(self):
        self.s.close()


class Browser:
    def __init__(self):
        self.dir = tempfile.mkdtemp(prefix="rxd-chrome-")
        self.log = open(os.path.join(self.dir, "log"), "wb")
        self.proc = subprocess.Popen(
            [find(), "--headless=new", "--remote-debugging-port=0", "--user-data-dir=" + self.dir,
             "--no-first-run", "--no-default-browser-check", "--disable-gpu", "--mute-audio",
             "--disable-background-networking", "--disable-component-update", "--disable-sync",
             "--disable-extensions", "--disable-dev-shm-usage", "--no-sandbox", "--use-mock-keychain",
             "--autoplay-policy=no-user-gesture-required",
             "--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1", "about:blank"],
            stdin=subprocess.DEVNULL, stdout=self.log, stderr=self.log)
        path, end = os.path.join(self.dir, "DevToolsActivePort"), time.monotonic() + 40
        self.port = None
        while time.monotonic() < end and self.proc.poll() is None:
            try:
                with open(path, encoding="ascii") as fh:
                    self.port = int(fh.readline())
                break
            except (OSError, ValueError):
                time.sleep(0.1)
        if not self.port:
            self.close()
            raise RuntimeError("Chrome didn't start")

    def page(self, url, width=1280, height=900, touch=False, before=""):
        """A fresh page with storage of its own. before: JavaScript run ahead of the page's."""
        with urllib.request.urlopen("http://127.0.0.1:%d/json/version" % self.port, timeout=10) as r:
            top = Socket(json.load(r)["webSocketDebuggerUrl"])
        try:
            def ask(i, method, **params):
                top.send(json.dumps({"id": i, "method": method, "params": params}))
                while True:
                    m = json.loads(top.recv())
                    if m.get("id") == i:
                        return m["result"]
            ctx = ask(1, "Target.createBrowserContext")["browserContextId"]
            tid = ask(2, "Target.createTarget", url="about:blank", browserContextId=ctx)["targetId"]
        finally:
            top.close()
        return Page(self, tid, url, width, height, touch, before)

    def close(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        self.log.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


class Page:
    def __init__(self, browser, tid, url, width, height, touch, before):
        self.ws = Socket("ws://127.0.0.1:%d/devtools/page/%s" % (browser.port, tid))
        self.n, self.errors, self.requests, self.touch = 0, [], [], touch
        for d in ("Page", "Runtime", "Network", "Log"):
            self.cmd(d + ".enable")
        self.size(width, height, touch)
        if before:
            self.cmd("Page.addScriptToEvaluateOnNewDocument", source=before)
        self.go(url)

    def size(self, width, height, touch=False):
        self.touch = touch
        self.cmd("Emulation.setDeviceMetricsOverride", width=width, height=height,
                 deviceScaleFactor=1, mobile=touch)
        self.cmd("Emulation.setTouchEmulationEnabled", enabled=touch)

    def go(self, url):
        self.cmd("Page.navigate", url=url)
        self.until("document.readyState === 'complete' && location.href !== 'about:blank'")

    def reload(self):
        self.js("window.__old = 1")
        self.cmd("Page.reload")
        self.until("!window.__old && document.readyState === 'complete'")

    def cmd(self, method, **params):
        self.n += 1
        self.ws.send(json.dumps({"id": self.n, "method": method, "params": params}))
        while True:
            m = json.loads(self.ws.recv())
            if m.get("id") == self.n:
                if "error" in m:
                    raise RuntimeError("%s: %s" % (method, m["error"].get("message")))
                return m["result"]
            self.event(m)

    def event(self, m):
        p = m.get("params", {})
        if m.get("method") == "Runtime.exceptionThrown":
            d = p["exceptionDetails"]
            self.errors.append((d.get("exception") or {}).get("description") or d.get("text"))
        elif m.get("method") == "Network.requestWillBeSent":
            r = p["request"]
            self.requests.append((r["method"], r["url"], r.get("postData")))

    def js(self, text):
        """The value of a JavaScript expression (a promise's once it settles)."""
        r = self.cmd("Runtime.evaluate", expression=text, returnByValue=True, awaitPromise=True,
                     userGesture=True)
        if "exceptionDetails" in r:
            d = r["exceptionDetails"]
            raise RuntimeError((d.get("exception") or {}).get("description") or d["text"])
        return r["result"].get("value")

    def until(self, text, seconds=15.0):
        """Wait for an expression to be true; its value, or an AssertionError saying what wasn't."""
        end, v = time.monotonic() + seconds, None
        while time.monotonic() < end:
            try:
                v = self.js(text)
            except RuntimeError as e:   # the page is loading
                v = str(e)
            else:
                if v:
                    return v
            time.sleep(0.05)
        raise AssertionError("not within %g s: %s (was %r)" % (seconds, text, v))

    def text(self, sel):
        return self.js("(document.querySelector(%s) || {}).innerText" % json.dumps(sel))

    def shown(self, sel):
        return bool(self.js("(e => !!e && e.offsetParent !== null || !!e && getComputedStyle(e).position === "
                            "'fixed' && !e.hidden)(document.querySelector(%s))" % json.dumps(sel)))

    def pressed(self, sel):
        return self.js("document.querySelector(%s).getAttribute('aria-pressed') === 'true'" % json.dumps(sel))

    def spot(self, sel, fx=0.5, fy=0.5):
        """Where sel is once scrolled to. It has to be there, enabled, and on top."""
        why = """(() => { const e = document.querySelector(%s);
            if (!e) return 'missing'; if (e.disabled || e.closest('fieldset:disabled')) return 'disabled';
            e.scrollIntoView({block: 'center', inline: 'center', behavior: 'instant'});
            const r = e.getBoundingClientRect(), x = r.left + r.width * %g, y = r.top + r.height * %g;
            if (!r.width || !r.height) return 'not shown';
            const t = document.elementFromPoint(x, y);
            if (!t || !(e.contains(t) || t.contains(e))) return 'covered by ' + (t ? t.tagName + '#' + t.id : 'nothing');
            return [x, y]; })()""" % (json.dumps(sel), fx, fy)
        end, v, was = time.monotonic() + 8, None, None
        while time.monotonic() < end:
            v = self.js(why)
            if isinstance(v, list) and v == was:    # there, and not on the move
                return v
            if v == "missing" and "data-mark" in sel:
                break
            was = v
            time.sleep(0.03)
        raise AssertionError("can't use %s: %s" % (sel, v))

    def click(self, sel, fx=0.5, fy=0.5):
        """Click sel, and nothing else: a banner that comes up just then moves
        the page, and a press that would land on what's there now is held back
        and made again."""
        for _ in range(8):
            x, y = self.spot(sel, fx, fy)
            self.js(GUARD % json.dumps(sel))
            if self.touch:
                self.cmd("Input.dispatchTouchEvent", type="touchStart", touchPoints=[{"x": x, "y": y}])
                self.cmd("Input.dispatchTouchEvent", type="touchEnd", touchPoints=[])
            else:
                for t in ("mousePressed", "mouseReleased"):
                    self.cmd("Input.dispatchMouseEvent", type=t, x=x, y=y, button="left", clickCount=1)
            if not self.js("(() => { const m = !!(window.aim && window.aim.missed); window.aim = null; return m; })()"):
                return
        raise AssertionError("can't use %s: it kept moving" % sel)

    def click_text(self, sel, text):
        """Click the first sel whose text has `text` in it."""
        for left in (3, 2, 1, 0):       # the page may draw its list again meanwhile
            mark = "t%d" % self.n
            self.until("(e => e && (e.dataset.mark = '%s'))([...document.querySelectorAll(%s)]"
                       ".find(e => e.innerText.includes(%s) && e.offsetParent !== null))"
                       % (mark, json.dumps(sel), json.dumps(text)))
            try:
                return self.click("[data-mark=%s]" % mark)
            except AssertionError as e:
                if "missing" not in str(e) or not left:
                    raise

    def key(self, name, mods=0):
        p = {"key": name, "modifiers": mods, "windowsVirtualKeyCode": KEYS.get(name, ord(name[0].upper()))}
        if name in KEYS:
            p["code"] = name
        text = {"Enter": "\r"}.get(name) or (name if len(name) == 1 else None)
        self.cmd("Input.dispatchKeyEvent", type="keyDown", **dict(p, **({"text": text} if text else {})))
        self.cmd("Input.dispatchKeyEvent", type="keyUp", **p)

    def type(self, sel, text, enter=True):
        self.click(sel)
        self.js("document.querySelector(%s).select()" % json.dumps(sel))
        self.cmd("Input.insertText", text=text)
        if enter:
            self.key("Enter")

    def slide(self, sel, value):
        """Set a range slider as dragging it does (input, then change)."""
        self.spot(sel)
        self.js("(e => { e.value = %r; e.dispatchEvent(new Event('input', {bubbles: true}));"
                " e.dispatchEvent(new Event('change', {bubbles: true})); })(document.querySelector(%s))"
                % (value, json.dumps(sel)))

    def wheel(self, sel, dx=0, dy=0, fx=0.5, fy=0.5, mods=0):
        x, y = self.spot(sel, fx, fy)
        self.cmd("Input.dispatchMouseEvent", type="mouseWheel", x=x, y=y, deltaX=dx, deltaY=dy, modifiers=mods)

    def drag(self, sel, dx, dy=0, steps=8, fx=0.5, fy=0.5):
        """A finger (or the mouse) down on sel, moved, and lifted."""
        x, y = self.spot(sel, fx, fy)
        if self.touch:
            self.cmd("Input.dispatchTouchEvent", type="touchStart", touchPoints=[{"x": x, "y": y}])
            for i in range(1, steps + 1):
                self.cmd("Input.dispatchTouchEvent", type="touchMove",
                         touchPoints=[{"x": x + dx * i / steps, "y": y + dy * i / steps}])
            self.cmd("Input.dispatchTouchEvent", type="touchEnd", touchPoints=[])
            return
        self.cmd("Input.dispatchMouseEvent", type="mousePressed", x=x, y=y, button="left", clickCount=1)
        for i in range(1, steps + 1):
            self.cmd("Input.dispatchMouseEvent", type="mouseMoved", x=x + dx * i / steps,
                     y=y + dy * i / steps, button="left", buttons=1)
        self.cmd("Input.dispatchMouseEvent", type="mouseReleased", x=x + dx, y=y + dy, button="left", clickCount=1)

    def close(self):
        try:
            self.cmd("Page.close")
        except (OSError, RuntimeError):
            pass
        self.ws.close()
