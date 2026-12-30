"""Road Spots Map service. While the device is parked and on a network, a small web server shows the spots that
Road Spots has learned and takes edits for it. It never opens the spots file: Road Spots writes a list for it and
applies its edit requests, both under fixed names in ZeroG's storage folder.

Who may open the page: the same people who can open Galaxy without a password. A request must come straight from
the local network to this device's own address, and carry a Galaxy session cookie that Galaxy itself accepts.
Nothing is logged; positions leave this process only in answers to such requests."""
import errno
import fcntl
import gzip
import hashlib
import http.client
import ipaddress
import json
import os
import re
import socket
import stat
import struct
import sys
import threading
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = 8098
GALAXY_PORT = 8082
EXPORT_NAME, REQUESTS_NAME = "road-spots.export.json", "road-spots.requests.json"
CLIPS_NAME, CLIPS_DIR, MAX_CLIP = "road-spots.clips.json", "road-spots.clips", 1 << 20   # written by Road Spots' clips worker
CLIP_PATH = re.compile(r"/clip/([1-9][0-9]{0,8})\.mp4\Z")
RANGE = re.compile(r"bytes=([0-9]{0,9})-([0-9]{0,9})\Z")
ACTIONS = ("confirm", "delete", "as_bump", "as_pothole", "speed")
MAX_EXPORT, MAX_BODY, MAX_WAITING, MAX_CLIENTS = 4 << 20, 2048, 50, 8
# The networks Galaxy treats as local (galaxy/http_server.py); the same rule is applied here.
LOCAL = tuple(ipaddress.ip_network(n) for n in ("127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16"))
PROXY_HEADERS = {"forwarded", "via", "x-real-ip", "x-client-ip", "x-original-forwarded-for", "cf-connecting-ip", "true-client-ip"}
TOKEN = re.compile(r"[A-Za-z0-9_\-=.~+/]{8,1024}")
POLICY = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data: https://tile.openstreetmap.org; "
          "media-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
# address -> (file in the package, content type, never changes)
PAGES = {
  "/": ("index.html.txt", "text/html; charset=utf-8", False),
  "/app.js": ("app.js.txt", "text/javascript; charset=utf-8", False),
  "/style.css": ("style.css.txt", "text/css; charset=utf-8", False),
  "/leaflet.js": ("leaflet.js.txt", "text/javascript; charset=utf-8", True),
  "/leaflet.css": ("leaflet.css.txt", "text/css; charset=utf-8", True),
}
MAP = None


def is_local(address):
  try:
    a = ipaddress.ip_address(address)
  except ValueError:
    return False
  return isinstance(a, ipaddress.IPv4Address) and any(a in n for n in LOCAL)


def own_address():
  """This device's address on the network its default route uses, without sending anything. None if there is none."""
  try:
    with open("/proc/net/route") as f:
      routes = [(int(r[6]), r[0]) for r in (line.split() for line in f.readlines()[1:]) if r[1] == "00000000" and int(r[3], 16) & 1]
    if not routes:
      return None
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
      raw = fcntl.ioctl(s.fileno(), 0x8915, struct.pack("256s", min(routes)[1][:15].encode()))   # SIOCGIFADDR
    return socket.inet_ntoa(raw[20:24])
  except (OSError, ValueError, IndexError):
    return None


def galaxy_accepts(token):
  """Ask Galaxy on this device whether it accepts the browser's session cookie. Only the status line is read."""
  conn = http.client.HTTPConnection("127.0.0.1", GALAXY_PORT, timeout=3)
  try:
    conn.request("GET", "/api/localization", headers={"Host": "127.0.0.1:%d" % GALAXY_PORT, "Cookie": "galaxy_session=" + token,
                                                      "Connection": "close"})
    return conn.getresponse().status == 200
  except (OSError, http.client.HTTPException):
    return False
  finally:
    conn.close()


def metered():
  return "openpilot.starpilot.software.zerog_meter" in sys.modules   # ZeroG loads it only into a metered service


class Map:
  def __init__(self, context):
    storage = getattr(context, "storage", None)
    self.folder = os.path.dirname(str(storage)) if storage else None
    self.files = os.path.dirname(os.path.abspath(__file__))
    self.lock = threading.Lock()
    self.pages, self.sessions, self.spots = {}, {}, (None, b"", b"", 0)
    self.server = self.thread = self.address = None
    self.problem, self.limit_hit, self.served, self.refused, self.faults = "", False, 0, 0, 0
    self.slots = threading.BoundedSemaphore(MAX_CLIENTS)
    for path, (name, kind, fixed) in PAGES.items():
      with open(os.path.join(self.files, name), "rb") as f:
        data = f.read(1 << 20)
      self.pages[path] = (data, gzip.compress(data, 6, mtime=0), kind, fixed, '"%s"' % hashlib.sha256(data).hexdigest()[:16])

  # ---- the shared folder
  def folder_ok(self):
    try:
      st = os.lstat(self.folder)
      return stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid() and not st.st_mode & 0o077
    except (OSError, TypeError):
      return False

  def read_shared(self, name, limit):
    """A regular file of this user in the shared folder, at most `limit` bytes, as parsed JSON; else None."""
    if not self.folder_ok():
      return None, None
    try:
      fd = os.open(os.path.join(self.folder, name), os.O_RDONLY | os.O_NOFOLLOW)
      with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_size > limit:
          return None, None
        return json.loads(f.read(limit + 1)), (st.st_mtime_ns, st.st_size)
    except (OSError, ValueError):
      return None, None

  def waiting(self):
    data, _ = self.read_shared(REQUESTS_NAME, 16384)
    rows = data.get("requests") if type(data) is dict and data.get("version") == 1 else None
    return rows if type(rows) is list else []

  def spot_list(self):
    """The list for the page, as JSON bytes (plain, gzip) and the number of spots. Every row is checked."""
    data, stamp = self.read_shared(EXPORT_NAME, MAX_EXPORT)
    waiting = len(self.waiting())
    made, clip_stamp = self.read_shared(CLIPS_NAME, 1 << 20)
    key = (stamp, waiting, metered(), clip_stamp)
    if self.spots[0] == key:
      return self.spots[1:]
    rows, note = [], ""
    if type(data) is not dict or data.get("version") != 1 or type(data.get("spots")) is not list:
      data, note = {}, "Road Spots has not written its list yet. It does so while parked; Road Spots 0.4.0 or newer is needed."
    for r in data.get("spots", [])[:5000]:
      if (type(r) is list and len(r) == 10 and type(r[0]) is int and r[1] in ("b", "p")
          and all(type(x) in (int, float) and x == x and abs(x) < 1e12 for x in r[2:])
          and -90 <= r[2] <= 90 and -180 <= r[3] <= 180 and r[6] in (0, 1)):
        rows.append([r[0], r[1], round(r[2], 6), round(r[3], 6), int(r[4]) % 360, int(r[5]), r[6], round(r[7], 1), int(r[8]), int(r[9])])
    def number(key):
      return int(data[key]) if type(data.get(key)) in (int, float) and 0 <= data[key] < 1e12 else 0
    # road clips: size and "approximate" for the listed spots only; the page asks for a clip by the spot's number
    clips, ids = {}, {r[0] for r in rows}
    made = made.get("clips") if type(made) is dict and made.get("version") == 1 else None
    for k, c in (made.items() if type(made) is dict else ()):
      if (type(k) is str and k.isdigit() and int(k) in ids and type(c) is list and len(c) == 3 and type(c[0]) is int
          and 0 < c[0] <= MAX_CLIP and c[1] in (0, 1)):
        clips[k] = [c[0], c[1]]
    # speeds set by hand: bump number -> the speed learned underneath; "fresh" = bumps still on the default speed
    bumps = {r[0] for r in rows if r[1] == "b"}
    own = {k: v for k, v in (data.get("own").items() if type(data.get("own")) is dict else ())
           if type(k) is str and k.isdigit() and int(k) in bumps and type(v) is int and 0 <= v <= 40}
    fresh = [x for x in (data.get("fresh") if type(data.get("fresh")) is list else ()) if type(x) is int and x in bumps]
    out = json.dumps({"version": 1, "time": number("time"), "override": number("override"), "now": int(time.time()), "spots": rows,
                      "waiting": waiting, "metered": metered(), "note": note, "clips": clips, "own": own, "fresh": fresh},
                     separators=(",", ":")).encode()
    self.spots = (key, out, gzip.compress(out, 5, mtime=0), len(rows))
    return self.spots[1:]

  def clip(self, number):
    """The clip of one spot as bytes, or None. The name is built from the number alone; links are not followed."""
    if not self.folder_ok():
      return None
    try:
      folder = os.path.join(self.folder, CLIPS_DIR)
      st = os.lstat(folder)
      if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        return None
      fd = os.open(os.path.join(folder, "%d.mp4" % number), os.O_RDONLY | os.O_NOFOLLOW)
      with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or not 0 < st.st_size <= MAX_CLIP:
          return None
        return f.read(MAX_CLIP)
    except OSError:
      return None

  def queue(self, request):
    """Add one checked edit to the requests file. Road Spots applies and deletes it on its next parked check."""
    with self.lock:
      if not self.folder_ok():
        return "Road Spots' storage folder is not available."
      rows = [r for r in self.waiting() if type(r) is dict][:MAX_WAITING]
      if len(rows) >= MAX_WAITING:
        return "Too many edits are waiting. Road Spots applies them while the car is parked."
      rows.append(request)
      path = os.path.join(self.folder, REQUESTS_NAME)
      try:
        fd = os.open(path + ".new", os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as f:
          json.dump({"version": 1, "requests": rows}, f, separators=(",", ":"))
        os.replace(path + ".new", path)
      except OSError:
        return "The edit could not be saved on the device."
    return ""

  # ---- who may ask
  def session_ok(self, token):
    if not token or not TOKEN.fullmatch(token):
      return False
    key, now = hashlib.sha256(token.encode()).digest(), time.monotonic()
    with self.lock:
      hit = self.sessions.get(key)
      if hit and hit[1] > now:
        return hit[0]
    ok = galaxy_accepts(token)
    with self.lock:
      if len(self.sessions) >= 64:
        self.sessions.clear()
      self.sessions[key] = (ok, now + (60.0 if ok else 5.0))
    return ok

  # ---- server
  def start(self):
    address = own_address()
    if address is None or not is_local(address):
      self.problem = ("Not connected to a home network: the map only runs on Wi-Fi or Ethernet with a private address."
                      if address else "No network: the map only runs while the device is on Wi-Fi or Ethernet.")
      return
    try:
      server = ThreadingHTTPServer((address, PORT), handler(self), bind_and_activate=False)
      server.daemon_threads, server.allow_reuse_address, server.request_queue_size = True, True, 8
      server.handle_error = lambda *a: None             # a broken connection is not worth a traceback (or a log line)
      server.server_bind(); server.server_activate()
    except OSError as error:
      self.problem = "Port %d is in use by something else." % PORT if error.errno == errno.EADDRINUSE else "The map could not open its port."
      return
    self.server, self.address, self.problem = server, address, ""
    self.thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.5}, daemon=True)
    self.thread.start()

  def stop(self):
    server, self.server, self.address = self.server, None, None
    if server is not None:
      server.shutdown()
      server.server_close()

  def tick(self):
    """Keep the server on the device's current address (it changes with the network)."""
    if self.server is not None and (own_address() != self.address or not self.thread.is_alive()):
      self.stop()
    if self.server is None:
      self.start()

  def report(self):
    if self.server is None:
      status, address = self.problem or "Stopped", "-"
    else:
      address = "http://%s:%d" % (self.address, PORT)
      status = "Running. Open Galaxy on this device first, then the address below."
      if self.limit_hit:
        status = "Today's data allowance for packages is used up (metered connection). Works again tomorrow or on home Wi-Fi."
      elif metered():
        status = "Running on a metered connection: only about 1 MB a day. Use home Wi-Fi for the map."
    try:
      count = "%d spots from Road Spots" % self.spot_list()[2]
    except Exception:
      count = "-"
    return {"status": status[:120], "address": address, "spots": count, "use": "%d pages sent, %d requests refused" % (self.served, self.refused)}


def handler(m):
  class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 10
    server_version, sys_version = "RoadSpotsMap", ""

    def log_message(self, *args):
      pass                                   # nothing is logged

    def answer(self, code, body, kind="text/plain; charset=utf-8", packed=None, cache="no-store", tag=None, span=None):
      if packed is not None and "gzip" in self.headers.get("Accept-Encoding", ""):
        body, encoding = packed, "gzip"
      else:
        encoding = None
      try:
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        if encoding:
          self.send_header("Content-Encoding", encoding)
        if tag:
          self.send_header("ETag", tag)
        if span:
          self.send_header("Accept-Ranges", "bytes")
          if code in (206, 416):
            self.send_header("Content-Range", span)
        self.send_header("Vary", "Accept-Encoding")
        self.send_header("Cache-Control", cache)
        self.send_header("Content-Security-Policy", POLICY)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "origin")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.end_headers()
        if self.command != "HEAD":
          self.wfile.write(body)
      except OSError as error:
        if error.errno == errno.EDQUOT:
          m.limit_hit = True                 # ZeroG's daily allowance on a metered connection
        self.close_connection = True
      if code < 400:
        m.served += 1
      else:
        m.refused += 1

    def refuse(self, code, text):
      self.close_connection = True
      self.answer(code, (text + "\n").encode())

    def allowed(self, write=False):
      """Galaxy's rule for passwordless local access, plus a Galaxy session that Galaxy itself confirms."""
      hosts, origins = self.headers.get_all("Host", []), self.headers.get_all("Origin", [])
      peer, here = self.client_address[0], self.connection.getsockname()[0]
      if len(hosts) != 1 or len(origins) > 1 or not is_local(peer) or not is_local(here):
        return self.refuse(403, "Local access only.")
      if any(k.lower() in PROXY_HEADERS or k.lower().startswith("x-forwarded-") for k in self.headers.keys()):
        return self.refuse(403, "Local access only.")
      site = "%s:%d" % (here, PORT)
      if hosts[0] != site or (origins and origins[0] != "http://" + site) or (write and not origins):
        return self.refuse(403, "Open the map by this device's own address: http://%s" % site)
      try:
        cookie = SimpleCookie()
        cookie.load(self.headers.get("Cookie", ""))
        token = cookie["galaxy_session"].value if "galaxy_session" in cookie else None
      except Exception:
        token = None
      if not m.session_ok(token):
        return self.refuse(401, "Open Galaxy on this device first (http://%s:%d), then load this page again." % (here, GALAXY_PORT))
      return True

    def serve(self):
      if not m.slots.acquire(blocking=False):
        return self.refuse(503, "Busy.")
      try:
        if len(self.path) > 64 or self.headers.get("Transfer-Encoding"):
          return self.refuse(400, "Bad request.")
        if self.command in ("GET", "HEAD"):
          if self.headers.get("Content-Length") not in (None, "0"):
            return self.refuse(400, "Bad request.")
          if self.path in m.pages or self.path == "/spots":
            if self.allowed() is not True:
              return
            if self.path == "/spots":
              plain, packed, _ = m.spot_list()
              return self.answer(200, plain, "application/json", packed)
            data, packed, kind, fixed, tag = m.pages[self.path]
            cache = "private, max-age=31536000, immutable" if fixed else "private, no-cache"
            if self.headers.get("If-None-Match") == tag:
              return self.answer(304, b"", kind, cache=cache, tag=tag)
            return self.answer(200, data, kind, packed, cache, tag)
          wanted = CLIP_PATH.match(self.path)
          if wanted:
            if self.allowed() is not True:
              return
            data = m.clip(int(wanted.group(1)))
            if data is None:
              return self.refuse(404, "No clip for this spot.")
            total, piece = len(data), self.headers.get("Range")
            if piece is None:
              return self.answer(200, data, "video/mp4", cache="private, no-store", span="-")
            r = RANGE.match(piece.strip())
            if not r or not (r.group(1) or r.group(2)):
              return self.answer(416, b"", "video/mp4", span="bytes */%d" % total)
            if r.group(1):
              first, last = int(r.group(1)), min(int(r.group(2)) if r.group(2) else total - 1, total - 1)
            else:
              first, last = max(0, total - int(r.group(2))), total - 1
            if first > last or first >= total:
              return self.answer(416, b"", "video/mp4", span="bytes */%d" % total)
            return self.answer(206, data[first:last + 1], "video/mp4", cache="private, no-store", span="bytes %d-%d/%d" % (first, last, total))
          return self.refuse(404, "Not found.")
        if self.command == "POST" and self.path == "/edit":
          length = self.headers.get("Content-Length", "")
          if not length.isdigit() or not 0 < int(length) <= MAX_BODY:
            return self.refuse(413, "Request too large.")
          if self.headers.get("Content-Type", "").split(";")[0].strip().lower() != "application/json":
            return self.refuse(415, "JSON only.")
          if self.allowed(write=True) is not True:
            return
          try:
            r = json.loads(self.rfile.read(int(length)))
          except (ValueError, OSError):
            return self.refuse(400, "Bad request.")
          if (type(r) is not dict or set(r) - {"id", "action", "kph"} or type(r.get("id")) is not int or not 0 < r["id"] < 2 ** 31
              or r.get("action") not in ACTIONS):
            return self.refuse(400, "Bad request.")
          clean = {"id": r["id"], "action": r["action"]}
          if r["action"] == "speed":
            if type(r.get("kph")) is not int or not (r["kph"] == 0 or 8 <= r["kph"] <= 40):
              return self.refuse(400, "Speed must be 8 to 40 km/h, or 0 for automatic.")
            clean["kph"] = r["kph"]
          problem = m.queue(clean)
          if problem:
            return self.refuse(503, problem)
          return self.answer(200, b'{"ok":true}', "application/json")
        return self.refuse(405, "Not allowed.")
      except Exception:
        m.faults += 1
        self.close_connection = True
      finally:
        m.slots.release()

    do_GET = do_HEAD = do_POST = do_PUT = do_DELETE = do_OPTIONS = do_PATCH = serve
  return Handler


def handle(event, data, context):
  """Nothing may be raised from here: ZeroG ends the worker on the first exception."""
  global MAP
  try:
    if MAP is None:
      MAP = Map(context)
    if event == "onroad":
      MAP.stop()                             # ZeroG also stops this worker when a drive starts
      MAP.problem = "Stopped while driving."
    elif event in ("startup", "tick", "offroad"):
      MAP.tick()
    out = MAP.report()
  except Exception as error:
    return {"status": "Stopped (%s)" % type(error).__name__, "address": "-", "spots": "-", "use": "-"}
  return {k: "".join(c if c.isprintable() else " " for c in v)[:120] for k, v in out.items()}
