"""Road Spots clips worker: a short piece of the small road recording for each spot, cut while parked.

Its own process, started by ZeroG only while parked and only with the "road clip" switch on. It reads two files
that the Road Spots service writes (the spot list and where each spot's last felt pass is in the recording), cuts
with the device's ffmpeg without re-encoding, and keeps the clips in a folder beside those files.

What it opens: only files named qcamera.ts (the small road camera recording) in folders whose name has the form
of a recorded drive. Never the cabin camera, never sound. It has no network access.

ffmpeg runs as a child that is never waited for: started in one step, looked at in a later one, ended after five
seconds. One at a time, one every three seconds at most."""
import json
import os
import re
import stat
import subprocess
import time

REALDATA = "/data/media/0/realdata"
FFMPEG = ("/usr/local/venv/bin/ffmpeg", "/usr/bin/ffmpeg", "/usr/local/bin/ffmpeg")
EXPORT_NAME, PASSES_NAME, CLIPS_NAME, CLIPS_DIR = "road-spots.export.json", "road-spots.passes.json", "road-spots.clips.json", "road-spots.clips"
VIDEO = "qcamera.ts"
ROUTE_FORM = re.compile(r"[0-9a-f]{8}--[0-9a-f]{10}\Z")
FOLDER_FORM = re.compile(r"([0-9a-f]{8}--[0-9a-f]{10})--([0-9]{1,5})\Z")
CLIP_FORM = re.compile(r"([1-9][0-9]{0,8})\.mp4\Z")
CLIP_BYTES = 600_000            # ffmpeg stops writing a clip here
TOTAL_BYTES = 50_000_000        # all clips together; the oldest go first
FREE_BYTES = 1_000_000_000      # nothing is cut with less free space than this
KILL_S, PAUSE_S, SCAN_S = 5.0, 3.0, 30.0
SEGMENT_S, FPS = 60.0, 20.0
CLOCK_SLACK_S = 2.0             # recording clock against the pass's clock
SETTLE_S = 15.0                 # a recording that changed this recently may still be written
NOT_YET_S = 600.0               # how long a pass waits for its recording to be finished (a lock can be left for ever)
BY_CLOCK = True                 # spots from before this version: found by clock time alone, marked approximate
STATE = None


def read_json(path, limit=4 << 20):
  """A regular file of this user, not a link, or None."""
  try:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd) as f:
      st = os.fstat(f.fileno())
      if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_size > limit:
        return None
      return json.load(f)
  except (OSError, ValueError, TypeError, RecursionError):
    return None


def private_dir(path):
  try:
    st = os.lstat(path)
    return stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid() and not st.st_mode & 0o077
  except (OSError, TypeError):
    return False


def number(x, low, high):
  return type(x) in (int, float) and x == x and low <= x <= high


class Cutter:
  def __init__(self, shared):
    self.shared = shared
    self.dir = os.path.join(shared, CLIPS_DIR)
    self.tmp = os.path.join(self.dir, "cutting.tmp")
    self.list = os.path.join(self.dir, "cutting.txt")
    self.clips = {}                  # spot id -> [bytes, approximate 0/1, clock time of the pass]
    # spot id -> clock time of the pass that could not be cut (not tried again). A search by the clock alone is
    # noted with a minus sign, so it can never stand in the way of the exact pass of the same second.
    self.failed = {}
    self.not_yet = {}                # (spot id, pass time) -> when its recording was first found unfinished
    self.todo = []
    self.job = None
    self.note = ""
    self.scan_at = self.started = 0.0
    self.written = None
    self.errors = 0
    self.loaded = False

  # ---- one step
  def step(self):
    now = time.monotonic()
    if self.job is not None:
      self.poll(now)
    if self.job is None:
      if now >= self.scan_at:
        self.scan_at = now + SCAN_S
        self.scan()
      elif self.todo and now - self.started >= PAUSE_S:
        self.start(self.todo.pop(0), now)
    self.write_state()

  # ---- what is there, what is wanted
  def scan(self):
    self.todo = []
    if not private_dir(self.shared):
      self.note = "Storage folder not ready"
      return
    try:
      os.makedirs(self.dir, mode=0o700, exist_ok=True)
    except OSError:
      pass
    if not private_dir(self.dir):
      self.note = "Clip folder not usable"
      return
    if not self.loaded:
      self.load_state()
    export = read_json(os.path.join(self.shared, EXPORT_NAME))
    rows = export.get("spots") if isinstance(export, dict) and export.get("version") == 1 else None
    if not isinstance(rows, list):
      self.note = "Waiting for Road Spots' list"
      return                               # nothing is removed on the strength of a missing or broken list
    live = {}
    for r in rows:
      if isinstance(r, list) and len(r) == 10 and type(r[0]) is int and 0 < r[0] < 10 ** 9 and number(r[9], 0, 4e9):
        live[r[0]] = r[9]
    self.tidy(live)
    passes = read_json(os.path.join(self.shared, PASSES_NAME))
    passes = passes.get("passes") if isinstance(passes, dict) and passes.get("version") == 1 else None
    wanted = []
    for key, p in (passes.items() if isinstance(passes, dict) else ()):
      if not (isinstance(key, str) and key.isdigit() and int(key) in live and isinstance(p, list) and len(p) == 5):
        continue
      if not (isinstance(p[0], str) and ROUTE_FORM.match(p[0]) and type(p[1]) is int and 0 <= p[1] < 100000 and type(p[2]) is int
              and 0 <= p[2] < 1200 and number(p[3], 0, 100) and number(p[4], 1.7e9, 4e9)):
        continue
      i = int(key)
      if (i not in self.clips or self.clips[i][2] != p[4] or self.clips[i][1]) and self.failed.get(i) != p[4]:
        wanted.append((p[4], i, p))
    exact = {int(k) for k in passes if isinstance(k, str) and k.isdigit()} if isinstance(passes, dict) else set()
    wanted.sort(reverse=True)              # newest pass first
    self.todo = [dict(spot=i, pass_=p, t=t, approx=0) for t, i, p in wanted]
    old = [(t, i) for i, t in live.items() if i not in exact and i not in self.clips and self.failed.get(i) != -t and t > 1.7e9]
    self.not_yet = {k: v for k, v in self.not_yet.items() if k[0] in live}
    if BY_CLOCK and old:
      self.todo += self.by_clock(sorted(old, reverse=True))
    self.note = ""
    if self.todo:
      if self.ffmpeg() is None:
        self.todo, self.note = [], "ffmpeg not found on this device"
      elif not os.path.isdir(REALDATA):
        self.todo, self.note = [], "No recordings on this device"
      else:
        try:
          room = os.statvfs(self.shared)
          if room.f_bavail * room.f_frsize < FREE_BYTES:
            self.todo, self.note = [], "Not enough free space for clips"
        except OSError:
          self.todo, self.note = [], "Free space unknown"

  def tidy(self, live):
    """The folder is the truth: clips of spots that are gone and anything that is not a clip are removed."""
    found = {}
    try:
      names = os.listdir(self.dir)
    except OSError:
      return
    for name in names:
      path = os.path.join(self.dir, name)
      m = CLIP_FORM.match(name)
      try:
        st = os.lstat(path)
        if m and stat.S_ISREG(st.st_mode) and int(m.group(1)) in live and int(m.group(1)) in self.clips:
          found[int(m.group(1))] = st.st_size
        elif stat.S_ISDIR(st.st_mode):
          os.rmdir(path)
        else:
          os.unlink(path)
      except OSError:
        pass
    self.clips = {i: [found[i], c[1], c[2]] for i, c in self.clips.items() if i in found}
    self.failed = {i: t for i, t in self.failed.items() if i in live}

  def by_clock(self, old):
    """Spots without a recorded pass: the recording whose minute holds the time the spot was last felt."""
    try:
      names = os.listdir(REALDATA)
    except OSError:
      return []
    ends = []
    for name in names[:20000]:
      m = FOLDER_FORM.match(name)
      if m:
        try:
          ends.append((os.lstat(os.path.join(REALDATA, name, VIDEO)).st_mtime, m.group(1), int(m.group(2))))
        except OSError:
          pass
    ends.sort()
    jobs = []
    for t, i in old:
      hit = next((e for e in ends if e[0] - SEGMENT_S <= t <= e[0]), None)
      if hit is None:
        self.failed[i] = -t                # that drive is no longer on the device
        continue
      # only a full minute has a known beginning: the drive must go on in a next file
      if not any(e[1] == hit[1] and e[2] == hit[2] + 1 for e in ends):
        self.failed[i] = -t
        continue
      frame = int(max(0.0, min(SEGMENT_S - 0.05, SEGMENT_S - (hit[0] - t))) * FPS)
      jobs.append(dict(spot=i, pass_=[hit[1], hit[2], frame, 0.0, t], t=t, approx=1))
    return jobs

  # ---- cutting
  @staticmethod
  def ffmpeg():
    for path in FFMPEG:
      if os.path.isfile(path) and os.access(path, os.X_OK):
        return path
    return None

  @staticmethod
  def source(route, segment):
    """The road recording of one minute: (path, time it was finished), or None. Nothing but that one file name."""
    folder = os.path.join(REALDATA, "%s--%d" % (route, segment))
    path = os.path.join(folder, VIDEO)
    try:
      if not stat.S_ISDIR(os.lstat(folder).st_mode) or os.path.lexists(os.path.join(folder, "rlog.lock")):
        return None
      st = os.lstat(path)
      return (path, st.st_mtime) if stat.S_ISREG(st.st_mode) and st.st_size > 0 else None
    except OSError:
      return None

  @staticmethod
  def unfinished(route, segment):
    """The recorder may still be writing this minute: its lock is there, or the file changed a moment ago."""
    folder = os.path.join(REALDATA, "%s--%d" % (route, segment))
    try:
      if not stat.S_ISDIR(os.lstat(folder).st_mode):
        return False
      if os.path.lexists(os.path.join(folder, "rlog.lock")):
        return True
      st = os.lstat(os.path.join(folder, VIDEO))
      return stat.S_ISREG(st.st_mode) and abs(time.time() - st.st_mtime) < SETTLE_S
    except OSError:
      return False

  def start(self, job, now):
    route, segment, frame, speed, t = job["pass_"]
    if self.unfinished(route, segment):
      # not a failure: looked at again at a later scan, for ten minutes
      first = self.not_yet.setdefault((job["spot"], t), now)
      if now - first < NOT_YET_S:
        return
      del self.not_yet[(job["spot"], t)]
      return self.fail(job)
    self.not_yet.pop((job["spot"], t), None)
    exe, cur = self.ffmpeg(), self.source(route, segment)
    if exe is None or cur is None:
      return self.fail(job)
    at = frame / FPS
    # the two clocks must agree: the pass lies inside the minute that this file ends
    if not -CLOCK_SLACK_S <= cur[1] - t <= SEGMENT_S - at + CLOCK_SLACK_S:
      return self.fail(job)
    lead, tail = (7.0, 2.0) if job["approx"] else (max(2.0, min(5.0, 25.0 / max(speed, 1.0))), 1.0)
    begin, length, inputs = at - lead, lead + tail, [cur[0]]
    if begin < 0.0:
      before = self.source(route, segment - 1) if segment > 0 and not job.get("single") else None
      if before is not None:
        inputs, begin = [before[0], cur[0]], begin + SEGMENT_S
      else:
        length, begin = length + begin, 0.0
    elif at + tail > SEGMENT_S and not job.get("single"):
      after = self.source(route, segment + 1)
      if after is not None:
        inputs = [cur[0], after[0]]
    cmd = [exe, "-v", "error", "-nostdin", "-y", "-threads", "1"]
    try:
      for leftover in (self.tmp, self.list):
        if os.path.lexists(leftover):
          os.unlink(leftover)
      if len(inputs) == 2:
        # the folder names were checked against the form of a drive name, so they hold nothing that needs quoting
        fd = os.open(self.list, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as f:
          f.write("ffconcat version 1.0\n" + "".join("file '%s'\n" % p for p in inputs))
        # the position goes after the input here: in front of a list ffmpeg takes it against the files' own clock
        cmd += ["-f", "concat", "-safe", "0", "-i", self.list, "-ss", "%.2f" % begin]
      else:
        cmd += ["-ss", "%.2f" % begin, "-i", inputs[0]]
      cmd += ["-t", "%.2f" % max(1.0, length), "-map", "0:v:0", "-an", "-sn", "-dn", "-c", "copy", "-movflags", "+faststart",
              "-fs", str(CLIP_BYTES), "-f", "mp4", self.tmp]
      proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              close_fds=True, preexec_fn=lambda: os.nice(5))
    except (OSError, ValueError, subprocess.SubprocessError):
      return self.fail(job)
    self.job, self.started = dict(job, proc=proc, two=len(inputs) == 2), now

  def poll(self, now):
    job = self.job
    code = job["proc"].poll()
    if code is None:
      if now - self.started < KILL_S:
        return
      try:
        job["proc"].kill()
        job["proc"].wait(timeout=1.0)
      except (OSError, subprocess.SubprocessError):
        pass
      code = -1
    self.job = None
    size = 0
    try:
      st = os.lstat(self.tmp)
      size = st.st_size if stat.S_ISREG(st.st_mode) else 0
    except OSError:
      pass
    if code != 0 or not 2000 <= size <= CLIP_BYTES + 100_000:
      if job["two"] and code != -1:
        self.todo.insert(0, dict({k: v for k, v in job.items() if k not in ("proc", "two")}, single=True))   # once more, one file only
        return
      return self.fail(job)
    i = job["spot"]
    others = sorted((c[2], k) for k, c in self.clips.items() if k != i)
    total = sum(c[0] for k, c in self.clips.items() if k != i) + size
    while total > TOTAL_BYTES and others:   # room for the new one: older clips go, and are not cut again for that pass
      seen, k = others.pop(0)
      if seen >= job["t"]:
        return self.fail(job)              # everything kept is newer than this one
      gone = self.clips.pop(k)
      total -= gone[0]
      self.failed[k] = -seen if gone[1] else seen      # with the sign of the kind of clip it was
      try:
        os.unlink(os.path.join(self.dir, "%d.mp4" % k))
      except OSError:
        pass
    if total > TOTAL_BYTES:
      return self.fail(job)
    try:
      os.chmod(self.tmp, 0o600)
      os.replace(self.tmp, os.path.join(self.dir, "%d.mp4" % i))
      self.clips[i] = [size, job["approx"], job["t"]]
      self.failed.pop(i, None)
    except OSError:
      self.fail(job)

  def fail(self, job):
    self.failed[job["spot"]] = -job["t"] if job["approx"] else job["t"]
    for leftover in (self.tmp, self.list):
      try:
        os.unlink(leftover)
      except OSError:
        pass

  # ---- the worker's own record, also read by the map and by the Road Spots card
  def load_state(self):
    self.loaded = True
    data = read_json(os.path.join(self.shared, CLIPS_NAME), 1 << 20)
    if not isinstance(data, dict) or data.get("version") != 1:
      return
    for name, target in (("clips", self.clips), ("failed", self.failed)):
      rows = data.get(name)
      for key, row in (rows.items() if isinstance(rows, dict) else ()):
        if isinstance(key, str) and key.isdigit() and 0 < int(key) < 10 ** 9:
          if name == "failed" and number(row, -4e9, 4e9):
            target[int(key)] = row
          elif (name == "clips" and isinstance(row, list) and len(row) == 3 and number(row[0], 0, CLIP_BYTES + 100_000)
                and row[1] in (0, 1) and number(row[2], 0, 4e9)):
            target[int(key)] = [int(row[0]), row[1], row[2]]

  def write_state(self):
    data = {"version": 1, "note": self.note, "waiting": len(self.todo) + (self.job is not None),
            "clips": {str(k): v for k, v in sorted(self.clips.items())}, "failed": {str(k): v for k, v in sorted(self.failed.items())}}
    if data == self.written or not private_dir(self.shared):
      return
    path = os.path.join(self.shared, CLIPS_NAME)
    try:
      fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
      with os.fdopen(fd, "w") as f:
        json.dump(data, f, separators=(",", ":"))
      os.replace(path + ".tmp", path)
      self.written = data
    except (OSError, ValueError, TypeError):
      pass


def step(context):
  """Called by ZeroG every three seconds while parked. An error here would only end this worker, never the Road
  Spots service; it is still caught, so one bad file does not end the clips until the next start."""
  global STATE
  try:
    if STATE is None:
      storage = getattr(context, "storage", None)
      if storage is None:
        return
      STATE = Cutter(os.path.dirname(str(storage)))
    if STATE.errors < 20:
      STATE.step()
  except Exception:
    if STATE is not None:
      STATE.errors += 1
      job, STATE.job = STATE.job, None
      try:
        if job is not None:
          job["proc"].kill()
      except Exception:
        pass
