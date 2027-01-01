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
import ssl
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
# Copies of the list (needs Road Spots 0.6.0): its own copy under a fixed name is what "Save a copy" sends; an
# uploaded copy is put beside it for Road Spots to check, summarise and, when asked, merge. This package never
# changes the list itself.
BACKUP_NAME, RESTORE_NAME, MAX_COPY, MAX_COPY_SPOTS = "road-spots.backup.json", "road-spots.restore.json", 4 << 20, 4000
COPY_ACTIONS = ("restore", "undo_restore", "take_over", "drop_upload")
# Speed bump lists (0.5.0): downloaded from one fixed place, checked against the sum in its index, and put into Road
# Spots' folder under a fixed name. The request carries nothing of the user; the host sees the device's internet
# address and which country was asked for.
LIST_SITE = ("https", "raw.githubusercontent.com", 443, "/sckndgn/ZeroG/data/osm/v1/")
MAPPED_NAME, MAPPED_INFO, PART = "road-spots.mapped.bin", "road-spots.mapped.json", "road-spots.mapped.bin.part"
LIST_MAGIC = b"RSMAP\x001\n"
MAX_LIST, MAX_INDEX, MAX_LISTS, SPARE = 40 << 20, 256 << 10, 400, 32 << 20
CODE = re.compile(r"[a-z]{2}(-[a-z0-9]{1,12})?\Z")
DAY = re.compile(r"20[0-9]{2}-(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])\Z")
LIST_ACTIONS = ("refresh", "download", "remove")
MODES = {"off": "Off", "voice": "Voice only", "felt": "Slow down after I've felt it once", "slow": "Slow down"}
SHA = re.compile(r"[0-9a-f]{64}\Z")
SUMS = ("new", "known", "filled", "never", "full", "bad", "held", "total")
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
    self.uploading = threading.Lock()
    self.index, self.index_at, self.job, self.worker, self.cancel = None, 0.0, dict(what="", code="", got=0, of=0, problem=""), None, threading.Event()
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

  def read_raw(self, name, limit):
    """The bytes of a regular file of this user in the shared folder, at most `limit`; else None."""
    if not self.folder_ok():
      return None
    try:
      fd = os.open(os.path.join(self.folder, name), os.O_RDONLY | os.O_NOFOLLOW)
      with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_size > limit:
          return None
        return f.read(limit + 1)
    except OSError:
      return None

  def keep_upload(self, body):
    """An uploaded copy: only looked at far enough to keep junk off the disk. Road Spots checks every field."""
    try:
      data = json.loads(body)
    except (ValueError, RecursionError, MemoryError):
      return "This is not a Road Spots copy."
    if (type(data) is not dict or data.get("format") != "road-spots-copy" or type(data.get("spots")) is not list
        or len(data["spots"]) > MAX_COPY_SPOTS):
      return "This is not a Road Spots copy."
    if data.get("type") != "backup":
      return "This file is not a full copy of a list and cannot be restored."
    if data.get("version") != 1:
      return "This copy was made by a newer Road Spots. Update Road Spots first."
    with self.lock:
      if not self.folder_ok():
        return "Road Spots' storage folder is not available."
      path = os.path.join(self.folder, RESTORE_NAME)
      try:
        fd = os.open(path + ".new", os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as f:
          f.write(body)
          f.flush()
          os.fsync(f.fileno())
        os.replace(path + ".new", path)
      except OSError:
        try:
          os.unlink(path + ".new")
        except OSError:
          pass
        return "The file could not be saved on the device."
    return ""

  @staticmethod
  def copy_state(c):
    """What Road Spots says about copies, for the page; every field checked."""
    def sums(x):
      return {k: x[k] for k in SUMS} if type(x) is dict and all(type(x.get(k)) is int and 0 <= x[k] <= 100000 for k in SUMS) else None
    if type(c) is not dict:
      return None                            # a Road Spots older than 0.6.0
    up = c.get("upload")
    if type(up) is dict and type(up.get("sha")) is str and SHA.match(up["sha"]) and sums(up.get("mine")) and sums(up.get("other")):
      up = {"sha": up["sha"], "same": up.get("same") is True, "mine": sums(up["mine"]), "other": sums(up["other"])}
    else:
      up = None
    note = c.get("note") if type(c.get("note")) is str and c["note"].isprintable() else ""
    return {"upload": up, "earlier": sums(c.get("earlier")), "undo": c.get("undo") is True, "note": note[:100]}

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
                      "waiting": waiting, "metered": metered(), "note": note, "clips": clips, "own": own, "fresh": fresh,
                      "copy": self.copy_state(data.get("copy"))},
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

  # ---- speed bump lists
  @staticmethod
  def list_row(r):
    """One line of the index, every field checked; None for anything else."""
    if (type(r) is dict and type(r.get("code")) is str and CODE.match(r["code"]) and type(r.get("name")) is str and 0 < len(r["name"]) <= 40
        and r["name"].isprintable() and type(r.get("date")) is str and DAY.match(r["date"]) and type(r.get("sha256")) is str and SHA.match(r["sha256"])
        and type(r.get("bytes")) is int and len(LIST_MAGIC) < r["bytes"] <= MAX_LIST and type(r.get("spots")) is int and 0 <= r["spots"] < 10 ** 8):
      return {k: r[k] for k in ("code", "name", "date", "sha256", "bytes", "spots")}
    return None

  def fetch(self, name, limit, sink=None):
    """GET one file of the list site: the bytes, or None after feeding sink(piece). Raises OSError/ValueError with
    a short reason. No redirects, no cookies, nothing of the user in the request."""
    scheme, host, port, base = LIST_SITE
    conn = (http.client.HTTPSConnection(host, port, timeout=20, context=ssl.create_default_context()) if scheme == "https"
            else http.client.HTTPConnection(host, port, timeout=20))
    try:
      conn.request("GET", base + name, headers={"User-Agent": "road-spots-map", "Accept-Encoding": "identity", "Connection": "close"})
      r = conn.getresponse()
      if r.status != 200:
        raise ValueError("the list site answered %d" % r.status)
      got, parts, end = 0, [], time.monotonic() + 900.0
      while True:
        piece = r.read(65536)
        if not piece:
          break
        got += len(piece)
        if got > limit:
          raise ValueError("the file is larger than announced")
        if self.cancel.is_set() or time.monotonic() > end:
          raise ValueError("stopped")
        sink(piece) if sink else parts.append(piece)
      return None if sink else b"".join(parts)
    except http.client.HTTPException:
      raise ValueError("the list site could not be read")
    finally:
      conn.close()

  def get_index(self):
    data = json.loads(self.fetch("index.json", MAX_INDEX))
    if type(data) is not dict or data.get("format") != 1 or type(data.get("lists")) is not list:
      raise ValueError("the list of countries is not in a form this version knows")
    rows, seen = [], set()
    for r in data["lists"][:MAX_LISTS]:
      row = self.list_row(r)
      if row and row["code"] not in seen:
        seen.add(row["code"])
        rows.append(row)
    source = data.get("source")
    self.index = dict(source=source if type(source) is str and 0 < len(source) <= 40 and source.isprintable() else "list", lists=sorted(rows, key=lambda r: r["name"]))
    self.index_at = time.monotonic()

  def get_list(self, code):
    """Download one country: into a part file, checked (length, sum, kind of file), then put in place of the old
    list in one step. Until then the old list stays as it is."""
    if self.index is None or time.monotonic() - self.index_at > 600.0:
      self.get_index()
    row = next((r for r in self.index["lists"] if r["code"] == code), None)
    if row is None:
      raise ValueError("this country is not in the list any more")
    if not self.folder_ok():
      raise ValueError("Road Spots' storage folder is not available")
    room = os.statvfs(self.folder)
    if room.f_bavail * room.f_frsize < row["bytes"] + SPARE:
      raise ValueError("not enough free storage on the device")
    part, final = os.path.join(self.folder, PART), os.path.join(self.folder, MAPPED_NAME)
    self.job.update(of=row["bytes"])
    try:
      os.unlink(part)
    except OSError:
      pass
    done = False
    fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
      with os.fdopen(fd, "wb") as f:
        total, head = hashlib.sha256(), []
        def sink(piece):
          if sum(map(len, head)) < len(LIST_MAGIC):
            head.append(piece)
          total.update(piece)
          f.write(piece)
          self.job["got"] += len(piece)
        self.fetch(row["code"] + ".bin", row["bytes"], sink)
        if self.job["got"] != row["bytes"]:
          raise ValueError("the download was cut off")
        if total.hexdigest() != row["sha256"]:
          raise ValueError("the file does not match its checksum. Right after a new list this can happen: try again in 5 minutes")
        if not b"".join(head).startswith(LIST_MAGIC):
          raise ValueError("the file is not a speed bump list")
        f.flush()
        os.fsync(f.fileno())
      if self.cancel.is_set():
        raise ValueError("stopped")
      info = dict(version=1, source=self.index["source"], fetched=time.strftime("%Y-%m-%d", time.gmtime()), **row)
      with os.fdopen(os.open(final + ".info", os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600), "w") as f:
        json.dump(info, f, separators=(",", ":"))
        f.flush()
        os.fsync(f.fileno())
      os.replace(part, final)
      os.replace(final + ".info", os.path.join(self.folder, MAPPED_INFO))
      done = True
    finally:
      if not done:
        for leftover in (part, final + ".info"):
          try:
            os.unlink(leftover)
          except OSError:
            pass

  def run(self, what, code=""):
    """Start a job in the background (one at a time): "" or why not."""
    with self.lock:
      if self.worker is not None and self.worker.is_alive():
        return "A download is already running."
      if metered():
        return "The device is on a metered connection. Use home Wi-Fi to download a list."
      self.cancel.clear()
      self.job = job = dict(what=what, code=code, got=0, of=0, problem="")
      def work():
        try:
          self.get_index() if what == "refresh" else self.get_list(code)
        except (OSError, ValueError) as error:
          job["problem"] = (str(error)[:100] if isinstance(error, ValueError) else "No connection to the list site, or the device's storage failed.")
        except Exception:
          job["problem"] = "The download failed."
          self.faults += 1
        job["what"] = ""
      self.worker = threading.Thread(target=work, daemon=True)
      self.worker.start()
    return ""

  def remove_list(self):
    self.cancel.set()
    if not self.folder_ok():
      return "Road Spots' storage folder is not available."
    for name in (MAPPED_NAME, MAPPED_INFO, PART):
      try:
        os.unlink(os.path.join(self.folder, name))
      except FileNotFoundError:
        pass
      except OSError:
        return "The list could not be removed."
    return ""

  def lists_state(self):
    """For the page: the list on the device, the countries on offer, a running download, what Road Spots does with
    the list, and the list's bumps passed lately."""
    job = dict(self.job)                     # first: a job seen as finished here has put both files in place
    info, _ = self.read_shared(MAPPED_INFO, 4096)
    have = self.list_row(info) if type(info) is dict and info.get("version") == 1 else None
    if have is not None:
      try:
        st = os.lstat(os.path.join(self.folder, MAPPED_NAME))
        if not stat.S_ISREG(st.st_mode) or st.st_size != have["bytes"]:
          have = None
        else:
          have["source"] = info["source"] if type(info.get("source")) is str and 0 < len(info["source"]) <= 40 and info["source"].isprintable() else "list"
      except OSError:
        have = None
    data, _ = self.read_shared(EXPORT_NAME, MAX_EXPORT)
    mine = data.get("mapped") if type(data) is dict and type(data.get("mapped")) is dict else None
    passed = []
    for r in (mine.get("passed") if mine and type(mine.get("passed")) is list else [])[:30]:
      if (type(r) is list and len(r) == 5 and type(r[0]) is int and 2 ** 31 <= r[0] < 2 ** 32 and all(type(x) in (int, float) and x == x for x in r[1:])
          and -90 <= r[1] <= 90 and -180 <= r[2] <= 180 and 0 <= r[4] < 1e12):
        passed.append([r[0], round(r[1], 6), round(r[2], 6), int(r[3]) % 360, int(r[4])])
    return json.dumps({"version": 1, "have": have, "index": self.index["lists"] if self.index else None, "source": self.index["source"] if self.index else "",
                       "job": {"what": job["what"], "code": job["code"], "got": job["got"], "of": job["of"], "problem": job["problem"]},
                       "metered": metered(), "known": mine is not None, "mode": MODES.get(mine.get("mode"), "") if mine else "",
                       "ok": bool(mine and mine.get("ok") is True), "passed": passed, "now": int(time.time())}, separators=(",", ":")).encode()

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
    self.cancel.set()                        # a download does not go on into a drive; its part file is removed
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

    def answer(self, code, body, kind="text/plain; charset=utf-8", packed=None, cache="no-store", tag=None, span=None, save_as=None):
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
        if save_as:
          self.send_header("Content-Disposition", 'attachment; filename="%s"' % save_as)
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
          if self.path == "/lists":
            if self.allowed() is not True:
              return
            return self.answer(200, m.lists_state(), "application/json")
          if self.path == "/copy":
            if self.allowed() is not True:
              return
            data = m.read_raw(BACKUP_NAME, MAX_COPY)
            if data is None:
              return self.refuse(404, "Road Spots has not made a copy yet. It does so while parked; Road Spots 0.6.0 or newer is needed.")
            return self.answer(200, data, "application/json", save_as="road-spots-copy.json")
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
        if self.command == "POST" and self.path == "/restore":
          length = self.headers.get("Content-Length", "")
          if not length.isdigit() or not 0 < int(length) <= MAX_COPY:
            return self.refuse(413, "The file is too large for a Road Spots copy.")
          if self.headers.get("Content-Type", "").split(";")[0].strip().lower() != "application/json":
            return self.refuse(415, "JSON only.")
          if self.allowed(write=True) is not True:
            return
          if not m.uploading.acquire(blocking=False):
            return self.refuse(503, "Another upload is running.")
          try:
            body, want = b"", int(length)
            try:
              while len(body) < want:
                piece = self.rfile.read(min(65536, want - len(body)))
                if not piece:
                  break
                body += piece
            except OSError:
              body = b""
            if len(body) != want:
              return self.refuse(400, "The upload was cut off.")
            problem = m.keep_upload(body)
          finally:
            m.uploading.release()
          if problem:
            return self.refuse(400, problem)
          return self.answer(200, b'{"ok":true}', "application/json")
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
          if type(r) is dict and r.get("action") in LIST_ACTIONS:
            if set(r) != ({"action", "code"} if r["action"] == "download" else {"action"}) or (r["action"] == "download" and not (type(r["code"]) is str and CODE.match(r["code"]))):
              return self.refuse(400, "Bad request.")
            problem = m.remove_list() if r["action"] == "remove" else m.run(r["action"], r.get("code", ""))
            if problem:
              return self.refuse(503, problem)
            return self.answer(200, b'{"ok":true}', "application/json")
          if type(r) is dict and r.get("action") == "ignore_mapped":
            if set(r) != {"action", "id"} or type(r["id"]) is not int or not 2 ** 31 <= r["id"] < 2 ** 32:
              return self.refuse(400, "Bad request.")
            problem = m.queue({"action": "ignore_mapped", "id": r["id"]})
            if problem:
              return self.refuse(503, problem)
            return self.answer(200, b'{"ok":true}', "application/json")
          if type(r) is dict and r.get("action") in COPY_ACTIONS:
            if r["action"] == "restore":
              if set(r) != {"action", "sha", "mine"} or type(r["sha"]) is not str or not SHA.match(r["sha"]) or type(r["mine"]) is not bool:
                return self.refuse(400, "Bad request.")
            elif set(r) != {"action"}:
              return self.refuse(400, "Bad request.")
            problem = m.queue(dict(r))
            if problem:
              return self.refuse(503, problem)
            return self.answer(200, b'{"ok":true}', "application/json")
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
