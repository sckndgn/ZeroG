"""Road Spots core: detection, matching and the spot store. Pure Python, no I/O except SpotStore.load/save."""
import json
import math
import os
from collections import deque

GPS_LAG_S = 0.24            # GPS position is this much older than the car's speed signal
EARTH = 111320.0
BUMP, POTHOLE = "b", "p"


def bdiff(a, b):
  return abs((a - b + 180.0) % 360.0 - 180.0)


def sdiff(a, b):
  """Turn from heading b to heading a in degrees, clockwise positive."""
  return (a - b + 180.0) % 360.0 - 180.0


def offset_m(lat0, lon0, lat, lon):
  """East, north in metres from (lat0, lon0) to (lat, lon)."""
  return (lon - lon0) * EARTH * math.cos(math.radians(lat0)), (lat - lat0) * EARTH


def advance(lat, lon, heading, metres):
  h = math.radians(heading)
  return (lat + metres * math.cos(h) / EARTH,
          lon + metres * math.sin(h) / (EARTH * max(.01, math.cos(math.radians(lat)))))


def along_across(lat0, lon0, heading, lat, lon):
  """Distance ahead (+) and to the right (+) of a point, seen from (lat0, lon0) looking along heading."""
  e, n = offset_m(lat0, lon0, lat, lon)
  h = math.radians(heading)
  return e * math.sin(h) + n * math.cos(h), e * math.cos(h) - n * math.sin(h)


class BumpDetector:
  """Speed bump = the car pitches by SWING degrees or more within WINDOW seconds.
  Feed pitch rate in rad/s at about 100 Hz. Returns (swing in degrees, time of the bump) once per bump, else None."""
  HP_HZ, LP_HZ, WINDOW, REFRACTORY = 0.3, 6.0, 1.0, 2.0

  def __init__(self, swing_deg=3.0):
    self.swing = swing_deg
    self.t = None
    self.hp_prev = self.hp = self.lp = self.angle = 0.0
    self.lows, self.highs = deque(), deque()     # sliding minimum and maximum of the last WINDOW seconds
    self.quiet_until = 0.0
    self.best = (0.0, 0.0)

  def update(self, t, rate):
    if self.t is None or not 0 < t - self.t < 0.1:
      self.t, self.hp_prev, self.hp, self.lp, self.angle = t, rate, 0.0, 0.0, 0.0
      self.lows.clear(); self.highs.clear()
      return None
    dt = t - self.t
    self.t = t
    a = 1.0 / (1.0 + 2 * math.pi * self.HP_HZ * dt)
    self.hp = a * (self.hp + rate - self.hp_prev)
    self.hp_prev = rate
    b = 2 * math.pi * self.LP_HZ * dt
    self.lp += (self.hp - self.lp) * b / (1.0 + b)
    self.angle = self.angle * (1.0 - 2 * math.pi * self.HP_HZ * dt) + math.degrees(self.lp) * dt
    lows, highs, angle, oldest = self.lows, self.highs, self.angle, t - self.WINDOW
    while lows and lows[-1][1] > angle:
      lows.pop()
    lows.append((t, angle))
    while lows[0][0] < oldest:
      lows.popleft()
    while highs and highs[-1][1] < angle:
      highs.pop()
    highs.append((t, angle))
    while highs[0][0] < oldest:
      highs.popleft()
    if t < self.quiet_until:
      return None
    lo, hi = lows[0], highs[0]
    swing = hi[1] - lo[1]
    if swing >= self.swing and swing > self.best[0]:
      self.best = (swing, (lo[0] + hi[0]) / 2.0)   # keep growing; the bump sits between the two extremes
      return None
    if self.best[0] and (swing < self.swing or t - self.best[1] > self.WINDOW):
      out, self.best = self.best, (0.0, 0.0)
      self.quiet_until = t + self.REFRACTORY
      return out
    return None


# Based on the pothole detector of eyezenheim2's openpilot fork (openpilot/selfdrive/potholes/jolts.py, branch
# planted_steering2, https://github.com/eyezenheim2/openpilot), MIT licence: the 0.25 s high-pass and the length of the
# filtered vector, which does not depend on how the device is mounted. Licence text: jolts.license.txt.
class JoltDetector:
  """Pothole = a short shake. Length of the acceleration vector after removing its slow part.
  Feed (x, y, z) in m/s2 at about 100 Hz. Returns the peak once per jolt, else None."""
  TAU, REFRACTORY, HOLD = 0.25, 1.0, 0.3

  def __init__(self, threshold=3.0):
    self.threshold = threshold
    self.t = None
    self.mean = [0.0, 0.0, 0.0]
    self.peak = 0.0
    self.peak_until = self.quiet_until = 0.0

  def update(self, t, x, y, z):
    if self.t is None or not 0 < t - self.t < 0.1:
      self.t, self.mean, self.peak = t, [x, y, z], 0.0
      return None
    k = min(1.0, (t - self.t) / self.TAU)
    self.t = t
    m = self.mean
    d = math.sqrt((x - m[0]) ** 2 + (y - m[1]) ** 2 + (z - m[2]) ** 2)
    m[0] += (x - m[0]) * k; m[1] += (y - m[1]) * k; m[2] += (z - m[2]) * k
    if t < self.quiet_until:
      return None
    if d >= self.threshold:
      if not self.peak:
        self.peak_until = t + self.HOLD
      self.peak = max(self.peak, d)
    if self.peak and t >= self.peak_until:
      out, self.peak = self.peak, 0.0
      self.quiet_until = t + self.REFRACTORY
      return out
    return None


COPY_FORMAT, COPY_MAX_BYTES, COPY_MAX_SPOTS = "road-spots-copy", 4 << 20, 4000
COPY_TYPE = "backup"       # the full list for its owner. Other types may follow (a reduced one to share); unknown ones are refused


def _is_install(x):
  return type(x) is str and len(x) == 16 and all(c in "0123456789abcdef" for c in x)


def write_json(path, data, mode=None):
  """Whole file or nothing: written beside the target, flushed to the disk, then renamed over it."""
  tmp = path + ".tmp"
  try:
    # ZeroG creates its storage folder only inside Context.save(), which this package does not use
    os.makedirs(os.path.dirname(path) or ".", mode=0o700, exist_ok=True)
    with open(tmp, "w") as f:
      json.dump(data, f, separators=(",", ":"))
      f.flush()
      os.fsync(f.fileno())
    if mode is not None:
      os.chmod(tmp, mode)
    os.replace(tmp, path)
    return True
  except (OSError, ValueError, TypeError):
    try:
      os.unlink(tmp)
    except OSError:
      pass
    return False


def read_copy(data):
  """A copy of a spot list as it came from outside: untrusted. Returns {"install", "spots", "bad"} with every
  field of every spot checked and unknown fields dropped, or None when it is not a copy this version reads.
  A spot with anything wrong is left out and counted in "bad"; nothing in it is repaired."""
  def num(x, low, high):
    return type(x) in (int, float) and x == x and low <= x <= high
  def whole(x, low, high):
    return type(x) is int and low <= x <= high
  def place(o):
    return type(o) is list and len(o) == 3 and num(o[0], -90, 90) and num(o[1], -180, 180) and num(o[2], 0, 360)
  def crumb(q):
    return type(q) is list and len(q) == 4 and num(q[0], 0, 400) and num(q[1], -90, 90) and num(q[2], -180, 180) and num(q[3], 0, 360)
  if type(data) is not dict or data.get("format") != COPY_FORMAT or data.get("type") != COPY_TYPE or data.get("version") != 1:
    return None
  rows = data.get("spots")
  if type(rows) is not list or len(rows) > COPY_MAX_SPOTS or not _is_install(data.get("install")):
    return None
  good, bad = [], 0
  for r in rows:
    ok = (type(r) is dict and r.get("kind") in (BUMP, POTHOLE) and num(r.get("lat"), -90, 90) and num(r.get("lon"), -180, 180)
          and num(r.get("hdg"), 0, 359.999) and whole(r.get("n"), 0, 100000) and r.get("conf") in (-1, 0, 1) and type(r.get("conf")) is int
          and num(r.get("peak"), 0, 1000) and num(r.get("v"), 0, 60) and whole(r.get("t"), 0, 1 << 40)
          and type(r.get("obs")) is list and len(r["obs"]) <= SpotStore.KEEP and all(place(o) for o in r["obs"]))
    paths = r.get("paths", []) if ok else []
    ok = ok and type(paths) is list and len(paths) <= 3 and all(type(p) is list and 0 < len(p) <= 6 and all(crumb(q) for q in p) for p in paths)
    ok = ok and all(k not in r or num(r[k], 0, 60) for k in ("vs", "vc", "fv")) 
    ok = ok and all(k not in r or whole(r[k], 0, 100000) for k in ("fast", "nb")) and ("q" not in r or whole(r["q"], 1, 100)) and all(k not in r or r[k] == 1 and type(r[k]) is int for k in ("hold", "map"))
    if not ok:
      bad += 1
      continue
    s = {k: r[k] for k in ("kind", "lat", "lon", "hdg", "n", "conf", "peak", "v", "t", "vs", "vc", "fv", "fast", "nb", "hold", "map", "q") if k in r}
    s["hdg"] = round(s["hdg"]) % 360
    s["obs"] = [list(o) for o in r["obs"]]
    if paths:
      s["paths"] = [sorted((list(q) for q in p), key=lambda q: q[0]) for p in paths]
    good.append(s)
  return {"install": data["install"], "spots": good, "bad": bad}


class SpotStore:
  """Spots per travel direction. A spot: id, kind, lat, lon, hdg, n (drives), conf (1 user confirmed,
  0 learned, -1 user deleted), peak, v (last manual passing speed m/s or 0), vs (speed set by the user for this
  bump, m/s; missing or 0 = none), obs (recent positions), drive. Since 0.5.0, all optional: fv (speed it was
  last felt at), m (drives in a row on which it was passed and not felt), fast (drive count a bump first felt at
  speed needs before it counts), vp ([speed, drive] of one unusual manual pass waiting to be confirmed), nb and db
  (drives on which it was felt as a speed bump, and the last of them; a bump from an older file has no nb and its
  n counts instead, so it works as it did). Since 0.6.1: map (1 = a bump that is also in the downloaded list).
  Spots of the downloaded list itself are never in this store; they have "mapped" (the list's source)."""
  RADIUS, HEADING, KEEP = 12.0, 35.0, 9
  CELL = 0.003  # degrees, about 250-330 m
  FAST_FELT = 50 / 3.6       # a bump first felt faster than this needs a second drive
  FAST_PASS = 45 / 3.6       # a driver's own pass faster than this says: no need to slow here
  UNUSUAL = 0.6              # a manual pass below this share of the stored speed (or above its inverse) must repeat
  GONE_BUMP, GONE_POTHOLE = 3, 6   # clean drives in a row after which a learned spot is dropped
  QUIET = 5                        # slowdowns in a row with nothing felt after which a learned bump is left alone

  def __init__(self, path=None, limit=4000):
    self.path, self.limit = path, limit
    self.spots, self.next_id, self.grid, self.dirty = [], 1, {}, False
    self.zones = []            # places where drives started or ended: nothing is learned around them
    self.clock = 0.0           # newest time of day this file has seen; the package's time never goes back before it
    self.restamp = False       # file from a version that stamped spots with the device clock, which can be wrong
    self.install = ""          # random name of this list (0.6.0); it travels with a copy, so a copy knows its home

  # -- persistence
  def load(self):
    try:
      if self.path and os.path.getsize(self.path) <= 4 << 20:
        with open(self.path) as f:
          data = json.load(f)
        self.spots = [s for s in data["spots"] if self._valid(s)]
        self.next_id = max([int(data.get("next", 1))] + [s["id"] + 1 for s in self.spots])
        self.zones = [[float(a), float(b)] for a, b in data.get("zones", [])][-12:]
        self.clock = float(data.get("clock", 0.0))
        self.restamp = "clock" not in data
        self.install = data["install"] if _is_install(data.get("install")) else ""
    except (OSError, ValueError, KeyError, TypeError):
      self.spots, self.next_id, self.zones, self.clock, self.restamp, self.install = [], 1, [], 0.0, False, ""
    self._index()
    return self

  ONE_OFF_DAYS, ONE_OFF_MAX = 60, 1500

  def kept(self, now):
    """Everything except stale one-off potholes: a shake felt once is kept for 60 days (newest 1500), so a
    second drive can confirm it even after a restart."""
    firm = [s for s in self.spots if s["kind"] == BUMP or s["n"] >= 2 or s["conf"]]
    loose = [s for s in self.spots if not (s["kind"] == BUMP or s["n"] >= 2 or s["conf"])]
    if now and self.restamp:
      for s in loose:
        s["t"] = int(now)       # their age is unknown: the 60 days start now
      self.restamp = False
    loose = [s for s in loose if not now or not s.get("t") or now - s["t"] <= self.ONE_OFF_DAYS * 86400]
    loose.sort(key=lambda s: s.get("t", 0), reverse=True)
    return firm + loose[:self.ONE_OFF_MAX]

  def save(self, now=0):
    """True when nothing is left to write. A failed write keeps `dirty`, so the caller can try again later."""
    if not self.path or not self.dirty:
      return True
    self.clock = max(self.clock, now)
    if not write_json(self.path, self.document(self.kept(now))):
      return False
    self.dirty = False
    return True

  def document(self, spots):
    d = {"version": 1, "next": self.next_id, "zones": self.zones, "clock": self.clock, "spots": spots}
    if self.install:
      d["install"] = self.install
    return d

  def name(self):
    """This list's random name, made on first use."""
    if not self.install:
      self.install, self.dirty = os.urandom(8).hex(), True
    return self.install

  # -- a copy of the list that may leave the device, and taking one in (0.6.0)
  def copy(self, now=0):
    """Everything a list needs to work as before, and nothing else: no drive names, no private-zone centres, no
    clips, times only to the day. What `take()` reads."""
    rows = []
    for s in self.kept(now):
      r = {k: s[k] for k in ("kind", "lat", "lon", "hdg", "n", "conf")}
      r["peak"], r["v"] = s.get("peak") or 0.0, s.get("v") or 0.0
      for k in ("vs", "vc", "fv", "fast", "nb", "hold", "map", "q"):
        if k in s:
          r[k] = s[k]
      r["t"] = int(s.get("t") or 0) // 86400 * 86400
      r["obs"] = s["obs"][-self.KEEP:]
      if s.get("paths") or s.get("path"):
        r["paths"] = s.get("paths") or [s["path"]]
      rows.append(r)
    return {"format": COPY_FORMAT, "type": COPY_TYPE, "version": 1, "day": int(max(self.clock, now)) // 86400, "install": self.name(), "spots": rows}

  def take(self, doc, mine=None, now=0, apply=False):
    """Merge a checked copy (`read_copy`) into this list; never replaces. Returns the summary; changes nothing
    unless apply. The same spot = what learning would take for the same spot (place and direction). For a spot
    the device knows, the device wins: from the copy come only what it lacks (approach, own speed, the user's
    mark) and the higher drive counts. New spots fill the room up to the limit, the firmest first; no spot of
    the device makes way. A copy from another list (`mine` false; None = judge by the list's name): the car
    slows for a spot from it only after it was felt here once (`hold`)."""
    rows, bad = doc["spots"], doc["bad"]
    if mine is None:
      mine = bool(self.install) and doc["install"] == self.install
    out = dict(new=0, known=0, filled=0, never=0, full=0, bad=bad, held=0, strange=0, mine=bool(mine), total=len(rows) + bad)
    # confirmed first, then learned bumps, potholes felt twice, "removed" marks, and one-off potholes last
    firm = lambda r: (r["conf"] == 1, r["conf"] == 0 and r["kind"] == BUMP, r["conf"] == 0 and r["n"] >= 2, r["conf"] == -1, r["t"])
    room = max(0, self.limit * 9 // 10 - len(self.spots))
    fresh, added = [], {}
    for r in sorted(rows, key=firm, reverse=True):
      best = None
      for s in list(self.near(r["lat"], r["lon"])) + added.get(self._cell(r["lat"], r["lon"]), []):
        if bdiff(r["hdg"], s["hdg"]) <= self.HEADING:
          d = math.hypot(*offset_m(s["lat"], s["lon"], r["lat"], r["lon"]))
          if d <= self.RADIUS and (best is None or d < best[0]):
            best = (d, s)
      if best is None:
        if len(fresh) >= room:
          out["full"] += 1
          continue
        s = dict(r, drive="", t=min(r["t"], int(now)) if now else r["t"])
        if "nb" in s:
          s["db"] = ""
        if s["conf"] != -1:
          out["strange"] += 1              # how many would be held back if this were someone else's copy
          if not mine:
            s["hold"] = 1
            out["held"] += 1
        fresh.append(s)
        # neighbours in the copy are compared with each other too, so a copy holding one spot twice adds it once
        for i in (-1, 0, 1):
          for j in (-1, 0, 1):
            c = self._cell(r["lat"], r["lon"]); added.setdefault((c[0] + i, c[1] + j), []).append(s)
        out["new"] += 1
        continue
      s = best[1]
      if any(s is f for f in fresh):
        out["known"] += 1
        continue
      gain = {}
      if not (s.get("paths") or s.get("path")) and r.get("paths"):
        gain["paths"] = r["paths"]
      if not self.own_speed(s) and self.own_speed(r):
        gain["vs"] = r["vs"]
      if s["conf"] == 0 and r["conf"] != 0:
        gain["conf"] = r["conf"]
        out["never"] += r["conf"] == -1
      if r["n"] > s["n"]:
        gain["n"] = r["n"]
      if s["kind"] == BUMP and r["kind"] == BUMP and type(r.get("nb")) is int and r["nb"] > self.bump_drives(s):
        gain["nb"] = r["nb"]
      out["filled" if gain else "known"] += 1
      if apply and gain:
        s.update(gain)
    if apply:
      for s in fresh:
        s["id"] = self.next_id
        self.next_id += 1
        self.spots.append(s)
      self._index()
      self.dirty = True
    return out

  @staticmethod
  def _valid(s):
    try:
      return (s["kind"] in (BUMP, POTHOLE) and -90 <= s["lat"] <= 90 and -180 <= s["lon"] <= 180 and 0 <= s["hdg"] < 360
              and type(s["id"]) is int and type(s["n"]) is int and s["conf"] in (-1, 0, 1) and isinstance(s["obs"], list))
    except (KeyError, TypeError):
      return False

  def _cell(self, lat, lon):
    return int(lat // self.CELL), int(lon // self.CELL)

  def _index(self):
    self.grid = {}
    for s in self.spots:
      self.grid.setdefault(self._cell(s["lat"], s["lon"]), []).append(s)

  def near(self, lat, lon):
    ci, cj = self._cell(lat, lon)
    for i in (ci - 1, ci, ci + 1):
      for j in (cj - 1, cj, cj + 1):
        yield from self.grid.get((i, j), ())

  # -- home zones
  def in_zone(self, lat, lon, radius):
    return any(math.hypot(*offset_m(z[0], z[1], lat, lon)) <= radius for z in self.zones)

  def add_zone(self, lat, lon, radius):
    """Remember a drive start or end, and forget learned spots around it. Whatever the user decided stays:
    confirmed spots, "never learn again" marks and spots with a speed of their own."""
    if not self.in_zone(lat, lon, radius / 2):
      self.zones = (self.zones + [[round(lat, 5), round(lon, 5)]])[-12:]
    before = len(self.spots)
    self.spots = [s for s in self.spots if s["conf"] != 0 or self.own_speed(s)
                  or math.hypot(*offset_m(lat, lon, s["lat"], s["lon"])) > radius]
    if len(self.spots) != before:
      self._index()
    self.dirty = True

  # -- learning
  def observe(self, kind, lat, lon, hdg, peak, drive, now=0, path=None, v=None):
    """One detection at car speed v (m/s, None = unknown). Returns the spot it was added to."""
    best = None
    for s in self.near(lat, lon):
      if bdiff(hdg, s["hdg"]) > self.HEADING:
        continue
      e, n = offset_m(s["lat"], s["lon"], lat, lon)
      d = math.hypot(e, n)
      if d <= self.RADIUS and (best is None or d < best[0]):
        best = (d, s)
    if best is None:
      s = dict(id=self.next_id, kind=kind, lat=round(lat, 6), lon=round(lon, 6), hdg=round(hdg) % 360, n=0, conf=0,
               peak=0.0, v=0.0, obs=[], drive="", t=0)
      self.next_id += 1
      self.spots.append(s)
      self.grid.setdefault(self._cell(s["lat"], s["lon"]), []).append(s)   # the stored, rounded position
    else:
      s = best[1]
    if s["conf"] == -1:
      return s                                   # the user deleted it: never learn it back
    fresh = best is None
    if kind == BUMP and s["kind"] == BUMP and "nb" not in s and not fresh:
      s["nb"], s["db"] = s["n"], s["drive"]      # a bump from a file older than 0.5.0: its drives so far count as bump drives
    if kind == BUMP and s["kind"] == POTHOLE and s["conf"] == 0:
      s["kind"], fresh = BUMP, True              # a pitch swing outranks a shake unless the user decided
    if kind == BUMP and s["kind"] == BUMP and s.get("db") != drive:
      # Drives are counted per kind (0.5.0): the drives on which a spot was only a shake do not make it a bump
      # that was "felt on 2 drives". n stays the count of all drives.
      s["db"], s["nb"] = drive, (s.get("nb") if type(s.get("nb")) is int else 0) + 1
    if s["drive"] != drive:
      s["drive"] = drive
      s["n"] += 1
      if path:
        self._add_path(s, path)
      s["obs"] = (s["obs"] + [[round(lat, 6), round(lon, 6), round(hdg)]])[-self.KEEP:]
      lats = sorted(o[0] for o in s["obs"]); lons = sorted(o[1] for o in s["obs"])
      old = self._cell(s["lat"], s["lon"])
      s["lat"], s["lon"] = lats[len(lats) // 2], lons[len(lons) // 2]
      x = sum(math.sin(math.radians(o[2])) for o in s["obs"]); y = sum(math.cos(math.radians(o[2])) for o in s["obs"])
      s["hdg"] = round(math.degrees(math.atan2(x, y))) % 360
      new = self._cell(s["lat"], s["lon"])
      if new != old:
        try:
          self.grid[old].remove(s)
        except (KeyError, ValueError):
          self._index()                          # index out of step with the spots: rebuild it, never fail
        else:
          self.grid.setdefault(new, []).append(s)
    s["peak"] = round(max(peak, s["peak"] * 0.8), 2)   # recent strength; clean_pass() fades it when nothing is felt
    s.pop("hold", None)                          # felt here: a spot from someone else's copy is now this car's own
    s.pop("m", None)                             # felt again: the count of clean passes starts over
    s.pop("q", None)                             # ... and so does the count of slowdowns with nothing felt
    if v is not None and v > 0.0:
      s["fv"] = round(v, 1)
    if kind == BUMP and s["kind"] == BUMP:
      if v is not None and v > self.FAST_FELT:
        if fresh:
          s["fast"] = s["nb"] + 1                # felt at speed and not known as a bump before: one more drive
      else:
        s.pop("fast", None)                      # felt at a speed where a pitch swing means a bump
    s["t"] = int(now)
    if len(self.spots) > self.limit:
      self._trim()
    self.dirty = True
    return s

  @staticmethod
  def _add_path(s, path):
    """Keep up to three ways of reaching the spot (it may be approached from different streets).
    A path is a list of [metres before the spot, lat, lon, heading]. A new pass over a known way renews the
    points it has and keeps the old ones where it has none (GPS was poor there), so a path never gets worse."""
    paths = s.get("paths") or ([s.pop("path")] if s.get("path") else [])
    def same(a, b):
      pairs = [(p, q) for p in a for q in b if abs(p[0] - q[0]) <= 10]
      near = [x for x in pairs if x[0][0] <= 110] or pairs     # streets join: judge by the last 110 m when both have it
      return bool(near) and all(bdiff(p[3], q[3]) <= 20 and math.hypot(*offset_m(p[1], p[2], q[1], q[2])) <= 12 for p, q in near)
    for i, old in enumerate(paths):
      if same(old, path):
        slots = {round(q[0] / 50.0) for q in path}
        paths[i] = sorted(path + [p for p in old if round(p[0] / 50.0) not in slots], key=lambda p: p[0])[:6]
        break
    else:
      paths = (paths + [path])[-3:]
    s["paths"] = paths

  def _trim(self):
    """Over the limit: the oldest one-off potholes go first, then the oldest of the rest; user decisions last."""
    self.spots.sort(key=lambda s: (s["conf"] != 0, s["kind"] == BUMP or s["n"] >= 2, s.get("t", 0)), reverse=True)
    del self.spots[self.limit * 9 // 10:]
    self._index()

  def clean_pass(self, s):
    """The car drove over learned spot s on its approach, with good GPS, at a speed it was felt at before, and
    nothing was felt. Call at most once per drive. A pothole's strength fades, so it goes quiet (one new hit
    brings it back); after GONE_BUMP / GONE_POTHOLE such drives in a row the spot is dropped. True = dropped.
    Spots the user confirmed or gave a speed are never touched."""
    if s["conf"] != 0 or self.own_speed(s):
      return False
    s["m"] = m = (s.get("m") if type(s.get("m")) is int else 0) + 1
    if s["kind"] == POTHOLE:
      s["peak"] = round(s["peak"] * 0.8, 2)
    self.dirty = True
    if m < (self.GONE_BUMP if s["kind"] == BUMP else self.GONE_POTHOLE):
      return False
    try:
      self.spots.remove(s)
    except ValueError:
      return False
    self._index()
    return True

  def unfelt(self, s, felt):
    """The car slowed for learned bump s and drove over it (0.6.1). Felt: the count starts over. Not felt: after
    QUIET such passes in a row the bump is "not felt lately": kept, shown, but neither slowed for nor announced
    until it is felt once (observe() clears the count). clean_pass() cannot judge such a bump: it is only judged
    at the speed it was felt at, and the car is slower. Never for a spot the user confirmed or gave a speed."""
    if felt:
      if s.pop("q", None) is not None:
        self.dirty = True
    elif s["conf"] == 0 and not self.own_speed(s):
      s["q"] = min(100, (s["q"] if type(s.get("q")) is int else 0) + 1)
      self.dirty = True

  def quiet(self, s):
    return s["conf"] == 0 and not self.own_speed(s) and type(s.get("q")) is int and s["q"] >= self.QUIET

  @staticmethod
  def held(s):
    """From someone else's copy and not felt here yet: the car does not slow for it."""
    return bool(s.get("hold"))

  @classmethod
  def waits(cls, s):
    """How many more drives a bump first felt at speed needs before it counts (0 = none)."""
    need = s.get("fast")
    return max(0, need - cls.bump_drives(s)) if type(need) is int else 0

  @staticmethod
  def bump_drives(s):
    """Drives on which s was felt as a speed bump (all its drives for a bump from a file older than 0.5.0)."""
    return s["nb"] if type(s.get("nb")) is int else s["n"]

  @classmethod
  def driver_fast(cls, s):
    """The driver's own last pass was faster than the package would ever take a bump: not a place to slow."""
    v = s.get("v")
    return type(v) in (int, float) and v > cls.FAST_PASS

  def spread_m(self, s):
    """Largest distance of a stored observation from the spot's position."""
    return max((math.hypot(*offset_m(s["lat"], s["lon"], o[0], o[1])) for o in s["obs"]), default=0.0)

  def manual_speed(self, s, v, drive=""):
    """The driver's own speed over this bump: the last pass counts, except one that is unlike the stored speed
    (below UNUSUAL of it, or above its inverse: creeping in a queue, or missing the bump). Such a pass only waits
    in "vp"; it becomes the speed when the next pass, on another drive, is like it, and is forgotten otherwise.
    A stored speed of 10 km/h or less is often a creep itself: a faster pass up to FAST_PASS replaces it at once.
    A new speed also clears any comfort reduction. The real speed is stored, also above 40 km/h (bump_speed()
    never asks for more than 40, and driver_fast() reads it)."""
    if v < 5 / 3.6:                        # slower was a stop
      return
    v = round(max(v, 8 / 3.6), 2)          # the package never asks for less than 8 km/h
    like = lambda a, b: self.UNUSUAL * b <= a <= b / self.UNUSUAL
    old, wait = s.get("v"), s.get("vp")
    if type(wait) is not list or len(wait) != 2 or type(wait[0]) not in (int, float) or wait[0] <= 0:
      wait = None
    if type(old) in (int, float) and old > 0 and not like(v, old) and not (old <= 10 / 3.6 and old < v <= self.FAST_PASS):
      if wait is None or wait[1] == drive:
        if wait is None:
          s["vp"] = [v, drive]             # the first unusual pass (a second report of the same pass changes nothing)
          self.dirty = True
        return
      if not like(v, wait[0]):
        s["vp"] = [v, drive]               # unlike the stored speed and unlike the waiting one: it waits instead
        self.dirty = True
        return
    s["v"] = v
    s.pop("vp", None)
    s["vc"] = 0.0
    self.dirty = True

  def set_speed(self, s, kph):
    """A crossing speed the user chose for this bump (8 to 40 km/h); 0 removes it. The learned speed stays."""
    s["vs"] = round(min(max(kph, 8), 40) / 3.6, 2) if kph else 0.0
    self.dirty = True

  @staticmethod
  def own_speed(s):
    """The user's speed for this bump in m/s, or 0.0. Anything that is not a sensible number counts as none."""
    v = s.get("vs")
    return float(v) if type(v) in (int, float) and 8 / 3.6 - 0.01 <= v <= 40 / 3.6 + 0.01 else 0.0

  def comfort_speed(self, s, v):
    """A lower speed chosen by the comfort option; kept apart from the driver's own speed."""
    s["vc"] = round(v, 2)
    self.dirty = True


NEAR_M = 40.0          # inside this distance the spot must lie straight ahead in a narrow corridor
CRUMB_SIDE_M = 4.0     # how far beside a learned approach point the car may be (lane width; GPS repeats within 1-2 m)
CRUMB_ALONG_M = 30.0
HOLD_SIDE_M = 8.0      # the same for a bump that is already being approached (another lane, GPS after a dropout)
SPAN_MAX_M = 160.0     # two neighbouring approach points this far apart at most are joined by a straight line
SPAN_BEND_DEG = 20.0   # ... and only if the road turns no more than this between them


def corridor(d):
  """Allowed sideways offset of a spot d metres straight ahead. Measured on 915 km of tracks: a point on the
  car's own path lies within about this for 99% at 25 m and 97% at 50 m; it is used inside 40 m, or up to
  250 m only for a spot that has no learned approach path."""
  return 3.0 + 0.04 * max(d, 0.0)


def _spans(s, path):
  """Stretches of a learned approach that no single point covers: (far point, near point, chord length, chord
  heading, bend) for neighbouring points, the spot itself being the nearest one. A point covers 30 m each way, so
  only longer steps are listed; a step that is too long, bends too much, or whose straight length does not fit
  the driven length is left out (the road between is unknown then)."""
  pts = [[0.0, s["lat"], s["lon"], s["hdg"]]] + sorted(path, key=lambda p: p[0])
  for near, far in zip(pts, pts[1:]):
    step = far[0] - near[0]
    if not 2.0 * CRUMB_ALONG_M < step <= SPAN_MAX_M:
      continue
    bend = bdiff(near[3], far[3])
    e, n = offset_m(far[1], far[2], near[1], near[2])
    chord = math.hypot(e, n)
    if bend > SPAN_BEND_DEG or abs(chord - step) > 0.2 * step:
      continue
    yield far, near, chord, math.degrees(math.atan2(e, n)) % 360.0, bend


def match(s, lat, lon, hdg, side_m=CRUMB_SIDE_M):
  """(distance in metres to spot s, which learned approach matched) if the car is on the way to it, else
  (None, None). The approach is its index in s["paths"], or -1 when the spot lies straight ahead.
  Far away the car must be on the path that led to the spot when it was learned, so a spot on a road
  beside ours does not match: within 30 m of a learned point, or on the straight line between two
  neighbouring points when the road is known to be nearly straight there. Close by, the spot must be straight
  ahead in a narrow corridor. side_m is 4 m for finding a spot; the caller may widen it for a bump it is
  already approaching."""
  if bdiff(hdg, s["hdg"]) <= SpotStore.HEADING:
    d, side = along_across(lat, lon, hdg, s["lat"], s["lon"])
    if -20.0 < d <= (NEAR_M if s.get("paths") else 250.0) and abs(side) <= corridor(d) + side_m - CRUMB_SIDE_M:
      return d, -1
  best = way = None
  for k, path in enumerate(s.get("paths") or ()):
    for dist, clat, clon, chdg in path:
      if bdiff(hdg, chdg) <= 25.0:
        a, side = along_across(clat, clon, chdg, lat, lon)
        if abs(a) <= CRUMB_ALONG_M and abs(side) <= side_m and (best is None or dist - a < best):
          best, way = dist - a, k
    for far, near, chord, line, bend in _spans(s, path):
      a, side = along_across(far[1], far[2], line, lat, lon)
      if 0.0 <= a <= chord:
        part = a / chord
        # a gently bending road leaves its chord by about length x bend / 8
        if (abs(side) <= side_m + chord * math.radians(bend) / 8.0 and bdiff(hdg, far[3] + sdiff(near[3], far[3]) * part) <= 25.0):
          d = far[0] - part * (far[0] - near[0])
          if best is None or d < best:
            best, way = d, k
  return best, way


def locate(s, lat, lon, hdg, side_m=CRUMB_SIDE_M):
  """Distance in metres to spot s if the car is on the way to it (negative once passed), else None. See match()."""
  return match(s, lat, lon, hdg, side_m)[0]


def known(s, d, way=None):
  """Does spot s have a learned approach that says where the road runs d metres before it? `way` is the approach
  that matched last (from match()), or None for any of them. False means: at this distance nothing was stored, so
  a position there cannot say whether the car is still on the way."""
  if d <= NEAR_M + 5.0:
    return True
  paths = s.get("paths") or ()
  if way is not None and 0 <= way < len(paths):
    paths = (paths[way],)
  for path in paths:
    if any(abs(p[0] - d) <= CRUMB_ALONG_M for p in path) or any(near[0] <= d <= far[0] for far, near, _, _, _ in _spans(s, path)):
      return True
  return not paths


def road_turn(s, d_from, d_to, hdg):
  """How far the road to spot s turns (degrees, clockwise positive) between d_from and d_to metres before it,
  read from the learned approach whose direction at d_from fits heading hdg best. 0 without a learned approach."""
  def at(knots, d):
    d = max(d, 0.0)
    for (d0, h0), (d1, h1) in zip(knots, knots[1:]):
      if d <= d1:
        return h0 + sdiff(h1, h0) * (d - d0) / max(d1 - d0, 1.0)
    return knots[-1][1]
  best = None
  for path in s.get("paths") or ():
    knots = [(0.0, s["hdg"])] + sorted((p[0], p[3]) for p in path)
    start = at(knots, d_from)
    if best is None or bdiff(start, hdg) < best[0]:
      best = (bdiff(start, hdg), sdiff(at(knots, d_to), start))
  return best[1] if best else 0.0


def straight_from(s, d_from, hdg, way=None, limit=50.0):
  """From how many metres before spot s its learned approach runs in the spot's own direction (within `limit`
  degrees) all the way to it: the distance of the farthest stored point before which no point points elsewhere.
  0.0 = already the nearest point points elsewhere; inf = no point does, or no approach is stored. The approach
  is the one being followed (way), else the one whose direction at d_from fits heading hdg best."""
  paths = s.get("paths") or ()
  if not paths:
    return float("inf")
  if way is not None and 0 <= way < len(paths):
    path = paths[way]
  else:
    path = min(paths, key=lambda path: bdiff(min(path, key=lambda p: abs(p[0] - d_from))[3], hdg) if path else 360.0)
  far = 0.0
  for p in sorted(path, key=lambda p: p[0]):
    if bdiff(p[3], s["hdg"]) > limit:
      return far
    far = p[0]
  return float("inf")


def ahead(store, lat, lon, hdg, speed, accept, horizon=250.0):
  """Nearest accepted spot ahead on the car's way: (distance m, spot) or None.
  lat/lon must already be advanced for GPS lag. accept(spot) -> bool applies the user's filters."""
  if speed < 3.0:
    return None                                  # GPS heading is not trustworthy when crawling
  best = None
  for s in store.near(lat, lon):
    if s["conf"] == -1 or not accept(s):
      continue
    d = locate(s, lat, lon, hdg)
    if d is not None and 0.0 < d <= horizon and (best is None or d < best[0]):
      best = (d, s)
  return best


REACH_M = 300.0         # no spot or approach point farther than this can match (250 m paths + 30 m + margin)


def passing(store, lat, lon, hdg):
  """Learned spots (not user-decided) the car is about to drive over: (distance m, spot) for each one 5 to 30 m
  ahead on its approach."""
  k = EARTH * math.cos(math.radians(lat))
  for s in store.near(lat, lon):
    if s["conf"] != 0:
      continue
    n = (s["lat"] - lat) * EARTH
    e = (s["lon"] - lon) * k
    if n * n + e * e > 1600.0:
      continue
    d = locate(s, lat, lon, hdg)
    if d is not None and 5.0 < d <= 30.0:
      yield d, s


def ahead_both(store, lat, lon, hdg, speed, pothole_ok, bump_ok, bump_horizon=250.0, skip=(), hole_ok=None):
  """One pass over the nearby spots: (nearest accepted pothole, nearest accepted bump), each (distance m, spot)
  or None. Same result as two ahead() calls. Most spots are dropped by a plain distance test before any
  direction maths. Bumps whose id is in skip are left out (the one being approached, the one just crossed).
  With hole_ok (0.5.0, "Slow down for potholes"), a pothole it accepts also competes for the second place, the
  spot to slow for; the first place, the pothole to warn of, is not affected by that."""
  if speed < 3.0:
    return None, None
  pothole = bump = None
  k = EARTH * math.cos(math.radians(lat))
  limit = REACH_M * REACH_M
  for s in store.near(lat, lon):
    n = (s["lat"] - lat) * EARTH
    e = (s["lon"] - lon) * k
    if n * n + e * e > limit or s["conf"] == -1:
      continue
    if s["kind"] == BUMP:
      if s["id"] not in skip and bump_ok(s):
        d = locate(s, lat, lon, hdg)
        if d is not None and 0.0 < d <= bump_horizon and (bump is None or d < bump[0]):
          bump = (d, s)
    else:
      warn = pothole_ok(s)
      slow = hole_ok is not None and s["id"] not in skip and hole_ok(s)
      if warn or slow:
        d = locate(s, lat, lon, hdg)
        if warn and d is not None and 0.0 < d <= 250.0 and (pothole is None or d < pothole[0]):
          pothole = (d, s)
        if slow and d is not None and 0.0 < d <= bump_horizon and (bump is None or d < bump[0]):
          bump = (d, s)
  return pothole, bump


def ramp_speed(v_bump, distance, decel, margin=5.0):
  """Speed allowed now so that a steady `decel` reaches v_bump `margin` metres before the bump."""
  return math.sqrt(v_bump * v_bump + 2.0 * decel * max(0.0, distance - margin))


def fix_ok(has_fix, accuracy, age_s):
  return bool(has_fix) and 0.0 <= accuracy <= 5.0 and 0.0 <= age_s <= 1.0
