"""A whole receiver on this machine, for the end-to-end tests: the real rxd on
a synthetic signal, the real radio, and real profile switches (rxd stops and
another starts, as under systemd). Everything it reads or keeps is in a
temporary directory; nothing reaches the network.

    with Live("fm-105.3") as rig:
        rig.url                      # rxd's address
        rig.post("tune", {"freq": 7.2e6})

systemctl, systemd-run, journalctl and chronyc are stand-ins on PATH.
"""
import json
import os
import random
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

import _paths

SYSTEMCTL = r'''#!{python}
import fnmatch, os, signal, subprocess, sys, time
run, args = {run!r}, [a for a in sys.argv[1:] if a != "--user"]
cmd, units = args[0], [a for a in args[1:] if not a.startswith("-") and a != "HUP"]
def pids():
    return {{f[:-4]: int(open(os.path.join(run, f)).read()) for f in os.listdir(run) if f.endswith(".pid")}}
def alive(pid):
    out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(out) and not out.startswith("Z")
def match(u):
    return [(n, p) for n, p in pids().items() if fnmatch.fnmatch(n, u)]
if cmd == "stop":
    for u in units:
        for n, p in match(u):
            if alive(p):
                os.kill(p, 15)
                for _ in range(200):
                    if not alive(p): break
                    time.sleep(.05)
                else: os.kill(p, 9)
            os.unlink(os.path.join(run, n + ".pid"))
elif cmd == "start":
    for u in units:
        if any(alive(p) for _, p in match(u)): continue
        name = u[len("rxd@"):-len(".service")]
        log = open(os.path.join(run, "rxd.log"), "a")
        p = subprocess.Popen([sys.executable, {rxd!r}, name, "--iq", os.environ.get("LIVE_IQ", "synth"),
                              "--audio", "null", "--http", "127.0.0.1:{port}"],
                             stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
        open(os.path.join(run, u + ".pid"), "w").write(str(p.pid))
elif cmd == "is-active":
    up = any(alive(p) for u in units for _, p in match(u))
    print("active" if up else "inactive"); sys.exit(0 if up else 3)
elif cmd == "kill":
    for u in units:
        for _, p in match(u): os.kill(p, 1)
'''

SYSTEMD_RUN = r'''#!{python}
import os, sys
a = sys.argv[1:]
while a and a[0].startswith("--"): a.pop(0)
os.execvp(a[0], a)
'''

RADIO = r'''#!{python}
import sys
sys.path.insert(0, {rxddir!r})
import radio
radio.RXD_URL = "http://127.0.0.1:{port}"
sys.argv[0] = "radio"
sys.exit(radio.main())
'''

CHRONYC = '''#!/bin/sh
echo "Reference ID    : 47505300 (GPS)"
echo "System time     : 0.000001 seconds fast of NTP time"
echo "Leap status     : Normal"
'''


def free_port():
    """A free port below the ones systems hand to outgoing connections: rxd
    leaves its port for a moment at every switch, and must get it back."""
    while True:
        port = random.randrange(20000, 32000)
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                pass


class Live:
    def __init__(self, profile="fm-105.3", switch=None, station=None, env=None, plan="manual"):
        """profile starts; switch confirms the upconverter's switch first
        ("upconvert" or "bypass"; None: nobody has said). plan is the band
        plan's setting (None: as on a first start)."""
        self.dir = tempfile.mkdtemp(prefix="rxd-live-")
        self.port = free_port()
        self.url = "http://127.0.0.1:%d" % self.port
        d = self.dir
        self.bin, self.run = os.path.join(d, "bin"), os.path.join(d, "run")
        self.home = os.path.join(d, "home")
        for p in (self.bin, self.run, self.home):
            os.makedirs(p)
        if station is None:
            station = _paths.STATION
        elif isinstance(station, dict):
            path = os.path.join(d, "station.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(station, fh)
            station = path
        if plan:
            conf = os.path.join(self.home, ".config", "rxd", "bands.json")
            os.makedirs(os.path.dirname(conf))
            with open(conf, "w", encoding="utf-8") as fh:
                json.dump({"plan": plan}, fh)
        fields = {"python": sys.executable, "run": self.run, "port": self.port,
                  "rxd": os.path.join(_paths.RXD, "rxd.py"), "rxddir": _paths.RXD}
        for name, text in (("systemctl", SYSTEMCTL), ("systemd-run", SYSTEMD_RUN), ("radio", RADIO)):
            self.script(name, text.format(**fields))
        self.script("chronyc", CHRONYC)
        self.script("journalctl", "#!/bin/sh\ntail -n 15 '%s/rxd.log'\n" % self.run)
        nowhere = "http://127.0.0.1:9/"
        self.env = dict(
            os.environ, HOME=self.home, PATH=self.bin + os.pathsep + os.environ.get("PATH", ""),
            TZ="UTC", LANG="C.UTF-8", OPENBLAS_NUM_THREADS="1", PYTHONDONTWRITEBYTECODE="1",
            RXD_RADIO=os.path.join(self.bin, "radio"), RXD_STATION=station,
            RXD_WEB=_paths.WEB, RXD_SWITCH=os.path.join(d, "switch.json"),
            RXD_LOCATION=os.path.join(d, "location.json"), RXD_FIND=os.path.join(d, "find"),
            RXD_MAPS=os.path.join(d, "maps"), RXD_BANDS="on",
            RXD_ALBIREO=nowhere, RXD_SWPC_FLUX=nowhere, RXD_SWPC_KP=nowhere, RXD_WSPRNET=nowhere,
            RXD_PROTOMAPS=nowhere + "%s.pmtiles", RXD_USGS=nowhere + "%s/%d/%d/%d",
            RXD_CALLSIGNS=os.path.join(d, "none.sqlite"), RXD_GPSD="off", RXD_TILES="")
        self.env.update(env or {})
        try:
            if switch:
                self.confirm(switch)
            else:   # nobody has said: radio asks before it switches, so resume into it, as at login
                state = os.path.join(self.home, ".config", "rxd", "radio")
                os.makedirs(state)
                with open(os.path.join(state, "active"), "w", encoding="ascii") as fh:
                    fh.write(profile + "\n")
            self.radio(*([profile] if switch else ["resume"]), check=True)
        except BaseException:
            self.close()
            raise

    def script(self, name, text):
        path = os.path.join(self.bin, name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(path, 0o755)

    def confirm(self, position):
        subprocess.run([sys.executable, "-c",
                        "import sys; sys.path.insert(0, %r); import station; "
                        "station.confirm_switch(%r)" % (_paths.RXD, position)],
                       env=self.env, check=True)

    def radio(self, *args, check=False):
        """Run radio as in a terminal."""
        out = subprocess.run([os.path.join(self.bin, "radio")] + list(args), env=self.env,
                             stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
        if check and out.returncode:
            raise RuntimeError("radio %s: %s\n%s" % (" ".join(args), out.stderr or out.stdout, self.log()))
        return out

    def log(self):
        try:
            with open(os.path.join(self.run, "rxd.log"), encoding="utf-8") as fh:
                return fh.read()
        except OSError:
            return ""

    # rxd's HTTP: (code, JSON)
    def ask(self, path, body=None):
        req = urllib.request.Request(self.url + "/api/v1/" + path,
                                     data=None if body is None else json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read() or b"{}")

    def get(self, path):
        code, doc = self.ask(path)
        if code != 200:
            raise RuntimeError("%s: %d %s" % (path, code, doc))
        return doc

    def post(self, path, body):
        return self.ask(path, body)

    def status(self):
        return self.get("status")

    def tuning(self):
        s = self.status()
        return s["profile"], s["freq"], s["mode"]

    def wait(self, fn, seconds=20.0):
        """Until fn() is true, rxd coming and going meanwhile. Its last value."""
        end, v = time.monotonic() + seconds, None
        while time.monotonic() < end:
            try:
                v = fn()
                if v:
                    return v
            except (OSError, RuntimeError, ValueError):
                pass
            time.sleep(0.1)
        return v

    def close(self):
        try:
            for f in os.listdir(self.run):
                if f.endswith(".pid"):
                    with open(os.path.join(self.run, f), encoding="ascii") as fh:
                        try:
                            os.kill(int(fh.read()), signal.SIGKILL)
                        except (OSError, ValueError):
                            pass
        finally:
            shutil.rmtree(self.dir, ignore_errors=True)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
