"""
DeepDreamer settings editor - a small local web app (Python standard library only).

    python editor\\server.py      (DeepDreamer.bat does this)

Serves the editor on http://127.0.0.1:8765, reads/writes settings.ini (keeping its comments),
runs the preview and the render (dream.py, which numbers finished videos) and plays the videos in output\\.
While venv\\ is missing or incomplete it serves an install page instead and builds it (installer.py).
The editor itself is only reachable from this computer. Its Renderer view can share this computer's renderer
with the network (the same API on port 8780, behind a key) and can send everything to another computer's
renderer instead: then this server forwards the API and media to it, and needs no installation of its own.
"""
import os, re, sys, json, time, glob, shutil, socket, secrets, threading, subprocess, configparser, webbrowser, http.client
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, unquote, parse_qs, quote

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from installer import Installer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INI = os.path.join(ROOT, "settings.ini")
OUTPUT = os.path.join(ROOT, "output")
ATTN_OUT = os.path.join(ROOT, "attngan", "last")  # latest text-to-image results
INIT_DIR = os.path.join(ROOT, "init_images")     # start images picked in the editor are copied here
CLIP_DIR = os.path.join(ROOT, "clips")           # clips for the video motion module are copied here
VIDEO_EXT = {".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/quicktime", ".mkv": "video/x-matroska",
             ".webm": "video/webm", ".avi": "video/x-msvideo"}
IMAGE_EXT = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".bmp": "image/bmp",
             ".webp": "image/webp", ".tif": "image/tiff", ".tiff": "image/tiff", ".gif": "image/gif"}
PY = os.path.join(ROOT, "venv", "Scripts", "python.exe")
PORT = int(sys.argv[sys.argv.index("--port") + 1]) if "--port" in sys.argv else int(os.environ.get("DREAM_EDITOR_PORT", "8765"))
VERSION = 9                   # bump with every change to the API; index.html and remote editors check it
INSTALL = Installer(ROOT)
TOKEN = secrets.token_hex(16)   # every API call must carry it, so other web pages can't drive the editor
SHARE_PORT = 8780              # this computer's renderer on the network (Renderer view: Start server); not 8766: Keysight IO Libraries holds it
DISCOVERY_PORT = 8780           # UDP: editors on the network ask "who renders here?"
CONF_PATH = os.path.join(ROOT, "renderer.json")   # this computer's renderer key, whether it serves, the renderer it uses


def load_conf():
    try:
        with open(CONF_PATH, encoding="utf-8") as fh:
            c = json.load(fh)
    except (OSError, ValueError):
        c = {}
    if not isinstance(c.get("key"), str) or len(c["key"]) < 14:
        c["key"] = "-".join(secrets.token_hex(2) for _ in range(3))   # 48 bits, easy to type on the other computer
    return c


def save_conf():
    with open(CONF_PATH + ".tmp", "w", encoding="utf-8") as fh:
        json.dump(CONF, fh, indent=1)
    os.replace(CONF_PATH + ".tmp", CONF_PATH)


CONF = load_conf()


# ----------------------------------------------------------------------------- settings.ini
def read_settings(path=INI):
    cp = configparser.ConfigParser(inline_comment_prefixes=("#", ";"), interpolation=None)
    cp.read(path, encoding="utf-8")
    s = {sec: {k: v.strip() for k, v in cp[sec].items()} for sec in ("render", "preview", "warp", "feed") if sec in cp}
    if "warp" not in s and "render" in s:
        s["warp"] = warp_from_old(s["render"])
    if "feed" not in s and "render" in s:
        s["feed"] = feed_from_old(s["render"])
    return s


def warp_from_old(render):
    """Files from before the motion stack have no [warp]; they open as the stack dream.py renders them with
    (warp_from_old there): zoom_rate as a Zoom module, the rotate_rate wobble as a Spin module on a sine."""
    zr, rr = float(render.get("zoom_rate", "0.4") or 0), float(render.get("rotate_rate", "0.05") or 0)
    w = {"stack": "zoom, spin" if rr > 0 else "zoom", "zoom.rate": str(zr)}
    if rr > 0:
        w["spin.rate"] = f"0 ~ sine(period=20.944, depth={min(1.0, 6 * rr):.4g})"
    return w


def feed_from_old(render):
    """Files from before the feed stack have no [feed]; they open as the stack dream.py renders them with
    (feed_from_old there): their noise as a Grain module with one fresh value per pixel."""
    noise = float(render.get("noise", "0") or 0)
    if noise <= 0:
        return {"stack": ""}
    return {"stack": "grain", "grain.amount": str(noise), "grain.life": "0", "grain.grid": "pixel"}


STACK_COMMENTS = {"warp": "; motion stack from the editor's Motion tab: modules run top to bottom (see README)",
                  "feed": "; feed stack from the editor's Feed tab: new material for the dream, top to bottom (see README)"}


def replace_stack(lines, name, vals):
    """A stack section ([warp], the Motion tab; [feed], the Feed tab) is always written whole: modules come and go,
    so updating it key by key would leave old ones behind. An empty dict removes it."""
    start = next((i for i, l in enumerate(lines) if re.match(rf"^\s*\[{name}\]\s*$", l)), None)
    if start is not None:
        end = next((i for i in range(start + 1, len(lines)) if re.match(r"^\s*\[.+\]\s*$", lines[i])), len(lines))
        while end > start and not lines[end - 1].strip():
            end -= 1
        del lines[start:end]
        while start < len(lines) and start > 0 and not lines[start - 1].strip() and not lines[start].strip():
            del lines[start]          # don't leave a double blank line where the section was
    if not vals:
        return lines
    block = [f"[{name}]", STACK_COMMENTS[name]]
    block += [f"{k} = {v}" for k, v in vals.items()]
    if start is None:   # new: put it after [render], before [preview]
        start = next((i for i, l in enumerate(lines) if re.match(r"^\s*\[preview\]\s*$", l)), len(lines))
        while start > 0 and not lines[start - 1].strip():
            start -= 1
        block = [""] + block
    lines[start:start] = block + ([""] if start < len(lines) and lines[start].strip() else [])
    return lines


def write_settings(new):
    """Update values in place so comments and layout survive; append keys the file doesn't have yet."""
    with open(INI, encoding="utf-8") as fh:
        lines = fh.read().splitlines()
    for name in ("warp", "feed"):
        if name in new:
            lines = replace_stack(lines, name, new.pop(name))
    sec, seen, last_key_line = None, {}, {}
    out = []
    for line in lines:
        m = re.match(r"^\s*\[(.+?)\]\s*$", line)
        if m:
            sec = m.group(1)
            out.append(line)
            continue
        m = re.match(r"^(\s*)([A-Za-z_][\w]*)(\s*=\s*)([^;#]*?)(\s*[;#].*)?$", line)
        if sec in new and m and not line.lstrip().startswith((";", "#")) and m.group(2) in new[sec]:
            key = m.group(2)
            val = str(new[sec][key]).strip()
            comment = m.group(5) or ""
            if val != m.group(4).strip():          # untouched values keep their line exactly as it was
                head = f"{m.group(1)}{key} = {val}"
                if comment:
                    head = head.ljust(26) if len(head) < 26 else head + " "
                    line = head + comment.lstrip()
                else:
                    line = head
            seen.setdefault(sec, set()).add(key)
        if sec and m and not line.lstrip().startswith((";", "#")):
            last_key_line[sec] = len(out)
        out.append(line)
    # keys that were not in the file: insert after the section's last key
    for s in sorted(new, key=lambda s: -last_key_line.get(s, -1)):
        missing = [k for k in new[s] if k not in seen.get(s, set())]
        if not missing:
            continue
        if s in last_key_line:
            at = last_key_line[s] + 1
            out[at:at] = [f"{k} = {new[s][k]}" for k in missing]
        else:
            out += ["", f"[{s}]"] + [f"{k} = {new[s][k]}" for k in missing]
    tmp = INI + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\r\n") as fh:
        fh.write("\n".join(out) + "\n")
    os.replace(tmp, INI)


# ----------------------------------------------------------------------------- jobs
class Job:
    def __init__(self):
        self.lock = threading.Lock()
        self.proc = None
        self.kind = None
        self.started = None
        self.ended = None
        self.code = None
        self.lines = []
        self.partial = ""
        self.frame = self.frames = 0
        self.result = None      # saved video name (render) or "preview.mp4"
        self.unfinished = None  # the video of a stopped render's finished part
        self.stopped = False
        self.by = None          # the other computer that started it, through the Renderer view

    def state(self):
        with self.lock:
            running = self.proc is not None and self.proc.poll() is None
            return dict(kind=self.kind, running=running, code=self.code, started=self.started, ended=self.ended,
                        frame=self.frame, frames=self.frames, result=self.result, stopped=self.stopped,
                        unfinished=self.unfinished, by=self.by,
                        log=self.lines[-40:] + ([self.partial] if self.partial.strip() else []))

    def _line(self, text):
        m = re.search(r"frame (\d+)/(\d+)", text)
        if m:
            self.frame, self.frames = int(m.group(1)), int(m.group(2))
            self.partial = text
            return
        m = re.search(r"Saved (?:video|motion) as (\S+\.(?:mp4|npz))", text)
        if m:
            self.result = m.group(1).replace("\\", "/")
        m = re.search(r"Saved the part rendered so far .* as (\S+\.mp4)", text)
        if m:
            self.unfinished = m.group(1).replace("\\", "/")
        if text.strip():
            self.lines.append(text.rstrip())
            self.lines = self.lines[-400:]

    def _reader(self, proc):
        buf = b""
        while True:
            ch = proc.stdout.read(1)
            if not ch:
                break
            if ch in (b"\n", b"\r"):
                with self.lock:
                    self._line(buf.decode("utf-8", "replace"))
                buf = b""
            else:
                buf += ch
        with self.lock:
            if buf:
                self._line(buf.decode("utf-8", "replace"))
            self.code = proc.wait()
            self.ended = time.time()
            if self.kind == "preview" and self.code == 0:
                self.result = "preview.mp4"
            if self.kind == "attngan" and self.code == 0:
                self.result = "attngan"

    def start(self, kind, opts=None, by=None):
        if not INSTALL.ready():
            raise RuntimeError("DeepDreamer is still being installed.")
        with self.lock:
            if self.proc is not None and self.proc.poll() is None:
                raise RuntimeError("Something is already running. Stop it first.")
            env = dict(os.environ, PYTHONUNBUFFERED="1")
            if kind == "preview":
                shutil.rmtree(os.path.join(ROOT, "work_preview"), ignore_errors=True)
                cmd = [PY, os.path.join(ROOT, "dream.py"), "--preview"]
            elif kind == "render":
                # renders for another computer go to output\remote, out of this computer's Videos; that editor copies them
                cmd = [PY, os.path.join(ROOT, "dream.py")] + (["--out", "output/remote"] if by else [])
            elif kind == "motion":   # extract a clip's motion for the video module (video_motion.py)
                o = opts or {}
                clip = resolve(str(o.get("clip", "")))
                if not os.path.isfile(clip):
                    raise ValueError("Pick a clip first.")
                source = o.get("source") if o.get("source") in ("flow", "codec") else "flow"
                gaps = o.get("gaps") if o.get("gaps") in ("zero", "hold") else "hold"
                cmd = [PY, os.path.join(ROOT, "video_motion.py"), clip, "--source", source, "--gaps", gaps]
            elif kind == "attngan":
                o = opts or {}
                ds = o.get("dataset") if o.get("dataset") in ("birds", "coco") else "birds"
                shutil.rmtree(ATTN_OUT, ignore_errors=True)
                cmd = [PY, os.path.join(ROOT, "attngan", "generate.py"), "--dataset", ds, "--seed", str(int(o.get("seed", 1))),
                       "--count", str(int(o.get("count", 4))), "--out", ATTN_OUT, str(o.get("prompt", ""))]
            else:
                raise ValueError(kind)
            # shares the editor's console window, so closing that window also stops a running render
            self.proc = subprocess.Popen(cmd, cwd=ROOT, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                         stderr=subprocess.STDOUT)
            self.kind, self.started, self.ended, self.code = kind, time.time(), None, None
            self.lines, self.partial, self.frame, self.frames, self.result, self.stopped = [], "", 0, 0, None, False
            self.unfinished, self.by = None, by
            threading.Thread(target=self._reader, args=(self.proc,), daemon=True).start()

    def stop(self, now=False):
        """A preview or render is asked to finish its frame and keep what is done (dream.py: the stop file); a render
        saves it as an unfinished video. Anything else, a second Stop, or no answer in 10 minutes ends it at once."""
        with self.lock:
            if self.proc is None or self.proc.poll() is not None:
                return False
            proc, again, self.stopped = self.proc, self.stopped, True
            work = {"render": "work", "preview": "work_preview"}.get(self.kind)
        if work and not now and not again:
            try:
                open(os.path.join(ROOT, work, "stop"), "w").close()
                threading.Thread(target=self._kill_later, args=(proc,), daemon=True).start()
                return True
            except OSError:
                pass
        # the render runs as python -> ffmpeg; take the whole tree down
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
        return True

    @staticmethod
    def _kill_later(proc):
        try:
            proc.wait(timeout=600)
        except subprocess.TimeoutExpired:
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)


JOB = Job()


# ----------------------------------------------------------------------------- videos
def list_videos():
    vids = []
    for p in glob.glob(os.path.join(OUTPUT, "*.mp4")):
        name = os.path.basename(p)
        m = re.match(r"^(\d+)-", name)
        ini = os.path.splitext(p)[0] + "_settings.ini"
        st = os.stat(p)
        s = read_settings(ini) if os.path.exists(ini) else {}
        vids.append(dict(name=name, num=int(m.group(1)) if m else None, size=st.st_size, mtime=st.st_mtime,
                         unfinished=name.endswith("-unfinished.mp4"),
                         settings=s.get("render"), warp=s.get("warp"), feed=s.get("feed")))
    vids.sort(key=lambda v: (v["num"] is None, -(v["num"] or 0), -v["mtime"]))
    return vids


def resolve(p):
    p = p.strip().strip('"')
    return p if os.path.isabs(p) else os.path.join(ROOT, p)


def save_clip(name, data):
    """Store a clip picked in the browser in clips\\ (reusing an identical one) and return its full path."""
    import hashlib
    base, ext = os.path.splitext(os.path.basename(name or "clip.mp4"))
    if ext.lower() not in VIDEO_EXT:
        raise ValueError("That is not a video file (use MP4, MOV, MKV, WEBM or AVI).")
    base = re.sub(r"[^\w\-. ]+", "_", base).strip(" .") or "clip"
    os.makedirs(CLIP_DIR, exist_ok=True)
    digest = hashlib.sha1(data).hexdigest()
    for i in range(1000):
        p = os.path.join(CLIP_DIR, f"{base}{'' if i == 0 else f'-{i}'}{ext.lower()}")
        if not os.path.exists(p):
            with open(p, "wb") as fh:
                fh.write(data)
            return p
        with open(p, "rb") as fh:
            if hashlib.sha1(fh.read()).hexdigest() == digest:
                return p
    raise ValueError("Too many clips with that name in clips.")


def motion_field(q):
    """The 64 px preview copy of a clip's extracted motion: 4-byte header length, JSON header, raw float16."""
    if ROOT not in sys.path:
        sys.path.insert(0, ROOT)
    import numpy as np, video_motion
    clip = resolve(q.get("clip", [""])[0])
    if not os.path.isfile(clip):
        return None, "clip not found"
    source = q.get("source", ["flow"])[0]
    p = video_motion.cache_path(clip, source if source in ("flow", "codec") else "flow", q.get("gaps", ["hold"])[0])
    if not os.path.exists(p):
        return None, "not extracted"
    z = np.load(p)
    pv = np.ascontiguousarray(z["preview"].astype(np.float16))
    head = json.dumps(dict(n=int(pv.shape[0]), h=int(pv.shape[2]), w=int(pv.shape[3]), fps=float(z["fps"]), aspect=float(z["aspect"]))).encode()
    return len(head).to_bytes(4, "little") + head + pv.tobytes(), None


def save_init_image(name, data):
    """Store an image picked in the browser in init_images\\ and return its full path."""
    import hashlib, io
    from PIL import Image
    try:
        with Image.open(io.BytesIO(data)) as im:
            im.verify()
    except Exception:
        raise ValueError("That file is not an image dream.py can read (use JPG, PNG, BMP, WEBP or TIFF).")
    base, ext = os.path.splitext(os.path.basename(name or "image.jpg"))
    ext = ext.lower() if ext.lower() in IMAGE_EXT else ".png"
    base = re.sub(r"[^\w\-. ]+", "_", base).strip(" .") or "image"
    os.makedirs(INIT_DIR, exist_ok=True)
    digest = hashlib.sha1(data).hexdigest()
    for i in range(1000):
        p = os.path.join(INIT_DIR, f"{base}{'' if i == 0 else f'-{i}'}{ext}")
        if not os.path.exists(p):
            with open(p, "wb") as fh:
                fh.write(data)
            return p
        with open(p, "rb") as fh:            # same picture picked again: reuse it
            if hashlib.sha1(fh.read()).hexdigest() == digest:
                return p
    raise ValueError("Too many images with that name in init_images.")


LIVE = {"live/preview.jpg": ("work_preview", "live.jpg"), "live/preview.json": ("work_preview", "live.jpg.json"),
        "live/render.jpg": ("work", "live.jpg"), "live/render.json": ("work", "live.jpg.json")}


def media_path(rel):
    """Only preview.mp4, the live frame of a running job and files directly in output\\ or output\\remote\\ are served."""
    rel = unquote(rel).replace("\\", "/")
    if rel == "preview.mp4":
        return os.path.join(ROOT, "preview.mp4")
    if rel in LIVE:
        return os.path.join(ROOT, *LIVE[rel])
    if rel.startswith("attngan/") and re.fullmatch(r"[\w.]+\.(png|json)", rel[8:]):
        return os.path.join(ATTN_OUT, rel[8:])
    for d in ("output/", "output/remote/"):   # remote: renders for another computer, which copies them from here
        if rel.startswith(d) and "/" not in rel[len(d):] and rel[len(d):] not in ("", ".", ".."):
            return os.path.join(ROOT, *d.split("/"), rel[len(d):])
    return None


# ----------------------------------------------------------------------------- renderers on the network
def local_ips():
    try:
        return sorted(set(socket.gethostbyname_ex(socket.gethostname())[2]) - {"127.0.0.1"})
    except OSError:
        return []


def about():
    """What this computer's renderer tells editors that find it or connect to it."""
    return dict(name=socket.gethostname(), port=SHARE_PORT, version=VERSION, status=INSTALL.status,
                gpu=INSTALL.info.get("gpu"), busy=JOB.state()["running"])


class Share:
    """This computer's renderer on the network: the editor's API on SHARE_PORT for every address, behind CONF["key"]
    (LanHandler), plus an answer to editors that look for renderers (find_renderers)."""
    def __init__(self):
        self.httpd = self.udp = None

    def start(self):
        if self.httpd:
            return
        try:
            self.httpd = ThreadingHTTPServer(("0.0.0.0", SHARE_PORT), LanHandler)
        except OSError as e:
            raise RuntimeError(f"Port {SHARE_PORT} is busy, so the server can't start ({e}).")
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        try:
            self.udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self.udp.bind(("", DISCOVERY_PORT))
            threading.Thread(target=self._answer, args=(self.udp,), daemon=True).start()
        except OSError:   # another DeepDreamer on this computer answers already; connecting by address still works
            self.udp = None

    def stop(self):
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()
            self.httpd = None
        if self.udp:
            self.udp.close()
            self.udp = None

    @staticmethod
    def _answer(sock):
        while True:
            try:
                data, addr = sock.recvfrom(64)
            except ConnectionResetError:   # Windows reports an earlier unreachable reply here; keep listening
                continue
            except OSError:                # closed by stop()
                return
            if data == b"DEEPDREAMER?":
                try:
                    sock.sendto(json.dumps(about()).encode(), addr)
                except OSError:
                    pass


SHARE = Share()
FOUND = []   # the last search for renderers


def find_renderers(wait=1.5):
    """Broadcast the question and collect the answers of renderers on this network (not this computer's own)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    s.settimeout(0.2)
    own = set(local_ips()) | {"127.0.0.1"}
    # 255.255.255.255 only leaves through one network card on Windows; the /24 guesses reach the others
    for target in {"255.255.255.255"} | {ip.rsplit(".", 1)[0] + ".255" for ip in own - {"127.0.0.1"}}:
        try:
            s.sendto(b"DEEPDREAMER?", (target, DISCOVERY_PORT))
        except OSError:
            pass
    found, end = {}, time.time() + wait
    while time.time() < end:
        try:
            data, (ip, _) = s.recvfrom(4096)
        except (socket.timeout, ConnectionResetError):
            continue
        except OSError:
            break
        try:
            a = json.loads(data)
            url = f"http://{ip}:{int(a['port'])}"
            if ip not in own:
                found[url] = dict(url=url, name=str(a.get("name", ip))[:80], gpu=bool(a.get("gpu")), busy=bool(a.get("busy")),
                                  ready=a.get("status") == "ready", same=a.get("version") == VERSION)
        except (ValueError, KeyError, TypeError, AttributeError):
            pass   # not a DeepDreamer answer
    s.close()
    return sorted(found.values(), key=lambda f: f["name"].lower())


def renderer_url(address):
    """'192.168.1.20', '192.168.1.20:8780' or 'http://pc:8780/' -> 'http://192.168.1.20:8780'."""
    u = urlparse("http://" + address.strip().removeprefix("http://").rstrip("/"))
    if not u.hostname:
        raise ValueError("Enter the renderer's address, like 192.168.1.20:8780.")
    host = f"[{u.hostname}]" if ":" in u.hostname else u.hostname
    return f"http://{host}:{u.port or 8780}"


def probe(url, key):
    """Check that a DeepDreamer renderer of this version answers at url and takes the key; returns its about()."""
    u = urlparse(url)
    conn = http.client.HTTPConnection(u.hostname, u.port, timeout=5)
    try:
        conn.request("GET", "/api/about", headers={"X-Key": key})
        r = conn.getresponse()
        body = r.read()
    except OSError as e:
        raise RuntimeError(f"Nothing answers at {u.netloc} ({e}). Is DeepDreamer open there, with its server started?")
    finally:
        conn.close()
    if r.status == 403:
        raise RuntimeError("Wrong key. The key is shown in the Renderer view on that computer.")
    try:
        a = json.loads(body) if r.status == 200 else None
    except ValueError:
        a = None
    if not isinstance(a, dict):
        raise RuntimeError(f"{u.netloc} is not a DeepDreamer renderer.")
    if a.get("version") != VERSION:
        raise RuntimeError(f"{a.get('name', u.netloc)} runs a different version of DeepDreamer. Update both computers to the same version.")
    return a


def remote_conn():
    """A connection to the renderer picked in the Renderer view, and the headers every request to it carries."""
    r = CONF["remote"]
    u = urlparse(r["url"])
    return (http.client.HTTPConnection(u.hostname, u.port, timeout=60),
            {"X-Key": r["key"], "X-Editor": socket.gethostname()[:60]})


def unreachable(e):
    return (f"The renderer {CONF['remote']['name']} isn't answering ({e}). Check that DeepDreamer is open there, "
            f"or pick another renderer in the Renderer view.")


class Fetch:
    """Copies what a remote renderer rendered for this computer (a finished video, or the unfinished part of a
    stopped one) into output\\, numbered here. The renderer keeps its own copy in output\\remote\\. Until the copy
    is done the job looks as if it were still running, so the editor shows the copy's progress."""
    def __init__(self):
        self.lock = threading.Lock()
        self.thread, self.key, self.done, self.size, self.error, self.failed = None, None, 0, 0, None, 0

    def patch(self, job):
        res = (job.get("result") if job.get("code") == 0 else None) or job.get("unfinished") or ""
        if job.get("running") or job.get("by") != socket.gethostname()[:60] or not res.startswith("output/remote/"):
            return job
        key = CONF["remote"]["url"] + "|" + res
        local = CONF.setdefault("fetched", {}).get(key)
        if local:
            return dict(job, **{"result" if job.get("result") == res else "unfinished": "output/" + local})
        with self.lock:
            if not (self.thread and self.thread.is_alive()):
                if self.error and self.key == key and time.time() - self.failed < 30:
                    return dict(job, log=job.get("log", []) + [f"Could not copy {res} to this computer: {self.error}"])
                self.key, self.done, self.size, self.error = key, 0, 0, None
                self.thread = threading.Thread(target=self._copy, args=(key, res), daemon=True)
                self.thread.start()
            return dict(job, running=True, copying=True, frame=self.done >> 20, frames=max(1, self.size >> 20))

    def _copy(self, key, res):
        try:
            got = CONF.setdefault("fetched", {})
            if not res.endswith("-unfinished.mp4"):   # the render went on and finished: its unfinished part goes
                old = got.pop(key[:-4] + "-unfinished.mp4", None)
                for p in ([os.path.join(OUTPUT, old), os.path.join(OUTPUT, old[:-4] + "_settings.ini")] if old else []):
                    if os.path.exists(p):
                        os.remove(p)
            stem_r = res[:-4]
            os.makedirs(OUTPUT, exist_ok=True)
            tmp = os.path.join(OUTPUT, "remote_copy.tmp")
            conn, headers = remote_conn()
            try:
                conn.request("GET", "/media/" + quote(res), headers=headers)
                r = conn.getresponse()
                if r.status != 200:
                    raise RuntimeError(f"the renderer answered {r.status}")
                self.size = int(r.getheader("Content-Length") or 0)
                with open(tmp, "wb") as fh:
                    while chunk := r.read(1 << 20):
                        fh.write(chunk)
                        self.done += len(chunk)
                if self.done != self.size:
                    raise RuntimeError("the copy was cut off")
                conn.request("GET", "/media/" + quote(stem_r + "_settings.ini"), headers=headers)
                r = conn.getresponse()
                ini = r.read() if r.status == 200 else None
            finally:
                conn.close()
            top = max([int(m.group(1)) for f in os.listdir(OUTPUT) if (m := re.match(r"^(\d+)-.*\.mp4$", f))] or [0])
            stem = f"{top + 1}-" + re.sub(r"^\d+-", "", os.path.basename(stem_r))
            os.replace(tmp, os.path.join(OUTPUT, stem + ".mp4"))
            if ini is not None:
                with open(os.path.join(OUTPUT, stem + "_settings.ini"), "wb") as fh:
                    fh.write(ini)
            got[key] = stem + ".mp4"
            save_conf()
        except Exception as e:
            with self.lock:
                self.error, self.failed = str(e), time.time()


FETCH = Fetch()


def renderer_state():
    r = CONF.get("remote")
    return dict(name=socket.gethostname(), serving=SHARE.httpd is not None, addresses=local_ips(), port=SHARE_PORT,
                key=CONF["key"], installed=INSTALL.ready(), remote=r and dict(url=r["url"], name=r["name"]), found=FOUND)


def renderer_post(path, data):
    if path == "/api/renderer/serve":
        if data.get("on"):
            INSTALL.start()
            SHARE.start()
        else:
            SHARE.stop()
        CONF["serve"] = bool(data.get("on"))
    elif path == "/api/renderer/find":
        FOUND[:] = find_renderers()
    elif path == "/api/renderer/use":   # no address: render on this computer again
        if data.get("address"):
            url, key = renderer_url(str(data["address"])), str(data.get("key", "")).strip()
            CONF["remote"] = dict(url=url, key=key, name=str(probe(url, key).get("name", url))[:80])
        else:
            CONF.pop("remote", None)
            INSTALL.start()
    else:
        raise ValueError("not found")
    save_conf()
    return renderer_state()


# ----------------------------------------------------------------------------- http
class Handler(BaseHTTPRequestHandler):
    server_version = "DeepDreamerEditor"
    lan = False      # LanHandler: this computer's renderer, as other computers' editors reach it
    DENIED = "The editor was restarted after this page was opened. Reload the page."

    def log_message(self, *a):
        pass

    def _host_ok(self):
        host = (self.headers.get("Host") or "").split(":")[0]
        return host in ("127.0.0.1", "localhost")

    def _send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _api_ok(self):
        return self._host_ok() and self.headers.get("X-Token") == TOKEN

    def _token_ok(self, q):   # for <img>/<video> URLs, which can't send headers
        return q.get("token", [""])[0] == TOKEN

    def _remote(self):
        return not self.lan and CONF.get("remote")

    def _forward(self, body=None):
        """Pass this request on to the renderer picked in the Renderer view and stream its answer back."""
        conn, headers = remote_conn()
        headers.update({k: self.headers[k] for k in ("Content-Type", "X-Filename", "Range") if self.headers.get(k)})
        try:
            conn.request(self.command, self.path, body=body, headers=headers)
            resp = conn.getresponse()
        except OSError as e:
            conn.close()
            return self._send(502, {"error": unreachable(e)})
        try:
            self.send_response(resp.status)
            for k in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges"):
                if resp.getheader(k):
                    self.send_header(k, resp.getheader(k))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            while self.command != "HEAD" and (chunk := resp.read(1 << 20)):
                self.wfile.write(chunk)
        except OSError:
            pass   # the browser cancels range requests while seeking, or the renderer went away mid-answer
        finally:
            conn.close()

    def _remote_job(self, path):
        """The renderer's job (and state), with this computer's own videos and the copy of what it rendered (Fetch)."""
        conn, headers = remote_conn()
        try:
            conn.request("GET", self.path, headers=headers)
            r = conn.getresponse()
            status, body = r.status, r.read()
        except OSError as e:
            return self._send(502, {"error": unreachable(e)})
        finally:
            conn.close()
        if status != 200:
            return self._send(status, body)
        j = json.loads(body)
        if path == "/api/state":
            j.update(job=FETCH.patch(j["job"]), videos=list_videos())
        return self._send(200, j if path == "/api/state" else FETCH.patch(j))

    def do_GET(self):
        if not self._host_ok():
            return self._send(403, {"error": "forbidden"})
        path = urlparse(self.path).path
        if path == "/api/setup":
            return self._send(200, INSTALL.state())
        if path in ("/", "/index.html"):   # a computer that renders elsewhere needs no installation of its own
            page = "index.html" if INSTALL.ready() or CONF.get("remote") else "setup.html"
            with open(os.path.join(os.path.dirname(__file__), page), encoding="utf-8") as fh:
                return self._send(200, fh.read().replace("__TOKEN__", TOKEN), "text/html; charset=utf-8")
        if path.startswith("/media/"):   # finished videos are this computer's, also when another one renders (Fetch)
            return self._forward() if self._remote() and not path.startswith("/media/output/") else self._media(path[len("/media/"):])
        if path in ("/warp.js", "/warp.css", "/feed.js", "/renderer.js"):   # the Motion and Feed tabs' stack editors and previews
            with open(os.path.join(os.path.dirname(__file__), path[1:]), encoding="utf-8") as fh:
                return self._send(200, fh.read(), "text/javascript; charset=utf-8" if path.endswith(".js") else "text/css; charset=utf-8")
        if path == "/api/image":   # thumbnail of the start image; <img> can't send headers, so the token is in the query
            q = parse_qs(urlparse(self.path).query)
            if not self._token_ok(q):
                return self._send(403, {"error": "forbidden"})
            if self._remote():
                return self._forward()
            p = q.get("path", [""])[0].strip().strip('"')
            if not os.path.isabs(p):
                p = os.path.join(ROOT, p)
            ext = os.path.splitext(p)[1].lower()
            if ext not in IMAGE_EXT or not os.path.isfile(p):
                return self._send(404, {"error": "not found"})
            with open(p, "rb") as fh:
                return self._send(200, fh.read(), IMAGE_EXT[ext])
        if path == "/api/clip":   # a picked clip, for the Motion tab's preview picture (token in the query, like /api/image)
            q = parse_qs(urlparse(self.path).query)
            if not self._token_ok(q):
                return self._send(403, {"error": "forbidden"})
            if self._remote():
                return self._forward()
            p = resolve(q.get("path", [""])[0])
            if os.path.splitext(p)[1].lower() not in VIDEO_EXT or not os.path.isfile(p):
                return self._send(404, {"error": "not found"})
            return self._media("", p)
        if not self._api_ok():
            return self._send(403, {"error": "missing token - reload the page"})
        if path == "/api/renderer" and not self.lan:
            return self._send(200, renderer_state())
        if self._remote():
            return self._remote_job(path) if path in ("/api/state", "/api/job") else self._forward()
        if not INSTALL.ready():
            return self._send(503, {"error": "DeepDreamer is still being installed - reload the page.", "setup": True})
        if path == "/api/motion":
            body, err = motion_field(parse_qs(urlparse(self.path).query))
            if body is None:
                return self._send(404, {"error": err, "missing": err == "not extracted"})
            return self._send(200, body, "application/octet-stream")
        if path == "/api/state":
            return self._send(200, dict(version=VERSION, settings=read_settings(), job=JOB.state(), videos=list_videos(),
                                        unfinished=os.path.isdir(os.path.join(ROOT, "work")),
                                        has_preview=os.path.exists(os.path.join(ROOT, "preview.mp4"))))
        if path == "/api/job":
            return self._send(200, JOB.state())
        if path == "/api/match":   # which ImageNet classes an imagenet-mode prompt picks
            if ROOT not in sys.path:
                sys.path.insert(0, ROOT)
            from prompts import match_classes
            matches, unmatched = match_classes(parse_qs(urlparse(self.path).query).get("prompt", [""])[0])
            return self._send(200, dict(matches=[[p, [n for _, n in m]] for p, m in matches], unmatched=unmatched))
        return self._send(404, {"error": "not found"})

    do_HEAD = do_GET

    def do_POST(self):
        # Take in the whole body before answering, even to refuse it: a browser whose upload is cut off halfway
        # only reports "Failed to fetch", not the reason.
        n = int(self.headers.get("Content-Length") or 0)
        path = urlparse(self.path).path
        limit = {"/api/upload_clip": 2 << 30, "/api/upload_image": 100 << 20}.get(path, 10 << 20)
        if n > limit:
            left = n
            while left > 0:
                chunk = self.rfile.read(min(left, 1 << 20))
                if not chunk:
                    break
                left -= len(chunk)
            return self._send(413, {"error": "That clip is larger than 2 GB." if path == "/api/upload_clip" else "That file is too large."})
        raw = self.rfile.read(n) if n else b""
        if not self._api_ok():
            return self._send(403, {"error": self.DENIED})
        try:
            if path == "/api/setup/retry":
                INSTALL.start()
                return self._send(200, {"ok": True})
            if path.startswith("/api/renderer/") and not self.lan:
                return self._send(200, renderer_post(path, json.loads(raw or b"{}")))
            if self._remote():
                return self._forward(raw)
            if not INSTALL.ready():
                return self._send(503, {"error": "DeepDreamer is still being installed - reload the page.", "setup": True})
            if path == "/api/upload_clip":
                saved = save_clip(unquote(self.headers.get("X-Filename") or ""), raw)
                return self._send(200, {"ok": True, "path": saved})
            if path == "/api/upload_image":
                saved = save_init_image(unquote(self.headers.get("X-Filename") or ""), raw)
                return self._send(200, {"ok": True, "path": saved})
            data = json.loads(raw or b"{}")
            if path == "/api/save":
                write_settings({s: {k: v for k, v in vals.items()} for s, vals in data.items() if s in ("render", "preview", "warp", "feed")})
                return self._send(200, {"ok": True, "settings": read_settings()})
            if path == "/api/run":
                JOB.start(data.get("kind"), data, by=(self.headers.get("X-Editor") or "another computer")[:60] if self.lan else None)
                return self._send(200, {"ok": True})
            if path == "/api/stop":
                return self._send(200, {"ok": JOB.stop()})
            if path == "/api/attngan_use":   # copy a generated image into init_images and return its path
                name = os.path.basename(str(data.get("file", "")))
                src = os.path.join(ATTN_OUT, name)
                if not re.fullmatch(r"\d+_stage3_256\.png", name) or not os.path.isfile(src):
                    raise ValueError("Generate an image first.")
                with open(src, "rb") as fh:
                    saved = save_init_image(f"attngan_{int(time.time())}.png", fh.read())
                return self._send(200, {"ok": True, "path": saved})
            if path == "/api/discard":
                if JOB.state()["running"]:
                    raise RuntimeError("Stop the running job first.")
                shutil.rmtree(os.path.join(ROOT, "work"), ignore_errors=True)
                return self._send(200, {"ok": True})
            return self._send(404, {"error": "not found"})
        except Exception as e:  # report to the page instead of dropping the connection
            return self._send(400, {"error": str(e)})

    def _media(self, rel, p=None):
        p = p or media_path(rel)
        if not p or not os.path.isfile(p):
            return self._send(404, {"error": "not found"})
        size = os.path.getsize(p)
        ctype = {**VIDEO_EXT, ".jpg": "image/jpeg", ".png": "image/png", ".json": "application/json"}.get(
            os.path.splitext(p)[1].lower(), "text/plain; charset=utf-8")
        start, end = 0, size - 1
        rng = self.headers.get("Range")
        m = re.match(r"bytes=(\d*)-(\d*)", rng or "")
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1)); end = int(m.group(2)) if m.group(2) else size - 1
            else:
                start = max(0, size - int(m.group(2)))
            end = min(end, size - 1)
            if start > end:
                self.send_response(416); self.send_header("Content-Range", f"bytes */{size}"); self.end_headers(); return
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        else:
            self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command == "HEAD":
            return
        try:
            with open(p, "rb") as fh:
                fh.seek(start)
                left = end - start + 1
                while left > 0:
                    chunk = fh.read(min(1 << 20, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
            pass   # the browser cancels range requests all the time while seeking


class LanHandler(Handler):
    """This computer's renderer for editors on other computers (Renderer view: Start server). Every request carries
    the key from renderer.json in X-Key, in place of the page token and the Host check."""
    lan = True
    DENIED = "This renderer refused the key. Connect to it again in the Renderer view."

    def _key_ok(self):
        return secrets.compare_digest((self.headers.get("X-Key") or "").encode(), CONF["key"].encode())

    _host_ok = _api_ok = _key_ok

    def _token_ok(self, q):
        return self._key_ok()

    def do_GET(self):
        path = urlparse(self.path).path
        if not self._key_ok():
            return self._send(403, {"error": self.DENIED})
        if path == "/api/about":
            return self._send(200, about())
        if path in ("/", "/index.html"):
            return self._send(404, {"error": "This is a DeepDreamer renderer: use it from the Renderer view of an editor."})
        return super().do_GET()

    do_HEAD = do_GET


def main():
    try:
        httpd = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError:
        print(f"Port {PORT} is busy - is the editor already open? Try http://127.0.0.1:{PORT}")
        webbrowser.open(f"http://127.0.0.1:{PORT}")
        return
    url = f"http://127.0.0.1:{PORT}"
    print(f"DeepDreamer editor running at {url}  (close this window to stop it)")
    save_conf()            # keeps a new key, so other computers stay connected after a restart
    if CONF.get("serve") or not CONF.get("remote"):
        INSTALL.start()    # checks venv and builds it if needed; the page shows the progress
    if CONF.get("serve"):
        try:
            SHARE.start()
            print(f"Renderer shared on the network at port {SHARE_PORT} (Renderer view)")
        except RuntimeError as e:
            print(e)
    if CONF.get("remote"):
        print(f"Rendering on {CONF['remote']['name']} ({CONF['remote']['url']})")
    if "--no-browser" not in sys.argv:
        webbrowser.open(url)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        SHARE.stop()
        JOB.stop(now=True)
        if INSTALL.proc is not None:
            subprocess.run(["taskkill", "/PID", str(INSTALL.proc.pid), "/T", "/F"], capture_output=True)


if __name__ == "__main__":
    main()
