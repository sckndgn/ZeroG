"""Road Spots service. A background thread reads the motion sensors and GPS, learns spots, and tells soundd
(voice) and the planner hook (slowdown) what is ahead over two private channels. handle() only reports and
applies Galaxy actions. Positions never leave this process except as distances."""
import hashlib
import json
import math
import re
import stat
import struct
import threading
import os
import time
from collections import deque

try:
  from . import core
except ImportError:                       # local simulation loads this file without its package
  import importlib.util
  import os
  _spec = importlib.util.spec_from_file_location("road_spots_core", os.path.join(os.path.dirname(__file__), "core.py"))
  core = importlib.util.module_from_spec(_spec)
  _spec.loader.exec_module(core)
try:
  from . import mapped
except ImportError:
  import importlib.util
  import os
  _spec = importlib.util.spec_from_file_location("road_spots_mapped", os.path.join(os.path.dirname(__file__), "mapped.py"))
  mapped = importlib.util.module_from_spec(_spec)
  _spec.loader.exec_module(mapped)

VOICE_CHANNEL, SLOW_CHANNEL = "roadSpotsVoice", "roadSpotsSlow"
# The hooks report back, each on a channel of its own (one sender per channel): monotonic ns, state bits.
PLAN_CHANNEL, SOUND_CHANNEL = "roadSpotsPlan", "roadSpotsSound"
STATE = struct.Struct("<QB")
PLAN_DEAD, PLAN_LIMITING = 2, 4         # bit 1 is always set; the planner hook failed / is lowering the speed right now
SOUND_OK, SOUND_POTHOLE, SOUND_SAVED, SOUND_AHEAD, SOUND_HOLE_SAVED = 2, 4, 8, 16, 32
# "Slow down for potholes" (0.5.0, off unless switched on)
HOLE_PAST_M = 8.0                       # a pothole is behind the car this far past its place (it is often not felt)
HOLE_HOLD_M = 60.0                      # the next pothole this close: the speed is held, not released in between
ROUGH_MAX_M = 300.0                     # a road with hole after hole: after this distance held, the package gives up
ROUGH_FREE_M = 150.0                    # ... until this much road without a known pothole has been driven
HOOK_WAIT_S = 20.0                      # a hook that said nothing this long into a drive is reported as not running
POTHOLE_GAP_S = 10.0                    # the least time between two pothole warnings
MPH = 0.44704
STALE_S = 0.5                           # car or control messages older than this: nothing is asked of the planner
MAX_BACK = 5 / 3.6                      # once above the speed limit of the package, slowing is possible again this far below it
VOICE = struct.Struct("<QIB")            # monotonic ns, sequence number, kind
VOICE_POTHOLE, VOICE_SAVED, VOICE_AHEAD, VOICE_HOLE_SAVED = 1, 2, 3, 4
SAVED_MAX_S = 6.0                       # "Speed bump saved" is spoken at most this long after the bump was felt
SAVED_QUIET_S = 2.0                     # ... and not this soon after a pothole warning was sent
SLOW = struct.Struct("<QIfff")
LEARN_PEAK = 3.0
QUIET_MIN_V, QUIET_LEAD = 1.5, True      # an unfelt slowed pass counts from this speed (m/s), also behind another car
SLOW_REACH_M, SLOW_WAIT_S = 30.0, 40.0   # a bump crossed below 3 m/s: how far and how long it may wait for a good position
CLEAN_M, CLEAN_S = 2.5, 5.0             # a position is "clean" at this accuracy or better, this long after a GPS dropout
BLIND_S, BLIND_M = 10.0, 150.0          # how long and how far a bump is approached on the car's speed alone, without GPS
TURN_DEG = 25.0                         # turning this much away from the learned approach without GPS ends the approach
GAP_M = 150.0                           # how far a bump is approached through a stretch for which no approach point is stored
CORNER_NOTICE_S = 1.5                   # time allowed for noticing that the turn was made (GPS age, one step)
CORNER_ROOM_M = 10.0                    # the least room assumed behind a corner
CORNER_LIMIT = 2.5                      # x the chosen braking: the start limit after a held corner
CORNER_DEG = 50.0                       # with more turn than this still to come on the learned approach, slowing waits for the turn
RESUME_S = 15.0                         # a bump lost while slowing for it and found again this soon is simply continued
SWING = {"low": 3.5, "normal": 3.0, "high": 2.5}
BRAKING = {"gentle": 0.4, "normal": 0.6, "firm": 0.8}
COMFORT = {"soft": 3.0, "medium": 4.0, "firm": 5.0}   # shake in m/s2 above which a pass counts as harsh
KPH = 1 / 3.6
SPEED_STEP = 2                          # km/h per press of "Slower" / "Faster" on the review page
# Shared with the Road Spots Map package, which has no access to the spots file: this package writes the list for
# it and reads its edit requests, both under fixed names in ZeroG's storage folder.
EXPORT_NAME, REQUESTS_NAME = "road-spots.export.json", "road-spots.requests.json"
REQUEST_ACTIONS = ("confirm", "delete", "as_bump", "as_pothole", "speed")
# Copies of the list (0.6.0), all in ZeroG's storage folder under fixed names, so they do not depend on where the
# package was installed from: this list's own copy (what the map's "Save a copy" sends and what a later install
# finds), a copy found from an earlier install, a copy uploaded through the map, and the mark of the running worker.
BACKUP_NAME, EARLIER_NAME, RESTORE_NAME, RUNNING_NAME = ("road-spots.backup.json", "road-spots.earlier.json",
                                                         "road-spots.restore.json", "road-spots.running")
# Speed bumps from a downloaded list (0.6.1): the list itself (written by the map package, only read here) and the
# mapped bumps the car passed lately (so the map page can offer "wrong, ignore this one").
MAPPED_NAME, PASSED_NAME = "road-spots.mapped.bin", "road-spots.mapped-passed.json"
# There is no choice that slows for a listed bump the car never felt: in the recorded drives one such request in
# five was for a place the car then did not drive over. A listed bump is only ever announced.
MAPPED_MODES = {"Voice only": "voice", "Slow down after I've felt it once": "felt"}
PASSED_KEEP = 30
RESTORE_KEEP_S = 600.0                  # an uploaded copy that is not applied is deleted after this, or when a drive starts
IDLE_TEXT = "Another Road Spots is already running; this one is idle"
# Road clips (optional): where the last felt pass of a spot is in the small road recording. The clips worker cuts.
PASSES_NAME, CLIPS_NAME = "road-spots.passes.json", "road-spots.clips.json"
VIDEO_TOPIC, VIDEO_FPS, VIDEO_FRAMES = "qNarrowRoadEncodeIdx", 20, 1200   # 20 pictures a second, 1,200 in a one-minute file
ROUTE_FORM = re.compile(r"[0-9a-f]{8}--[0-9a-f]{10}\Z")
RUNTIME = None


class Both:
  """The learned list and the loaded part of the downloaded one, for a search."""
  def __init__(self, learned, listed):
    self.learned, self.listed = learned, listed

  def near(self, lat, lon):
    yield from self.learned.near(lat, lon)
    yield from self.listed.near(lat, lon)


class Runtime:
  def __init__(self, context):
    s = context.settings
    self.learn = s.get("learn", True)
    # Two menus (0.6.1): which spots are announced ahead, and which are announced when they are saved. A choice
    # names what it covers, so a later choice with more kinds in it still reads correctly here.
    warn, saved = self.choice(s, "voiceWarnings", "Potholes"), self.choice(s, "savedVoice", "Off")
    self.voice, self.bump_voice = "pothole" in warn, "bump" in warn
    self.saved_voice, self.hole_saved_voice = "bump" in saved, "pothole" in saved
    self.warn_s = float(s.get("potholeWarnSeconds", 4))
    self.min_peak = s.get("potholeMinPeak", 60) / 10.0
    self.pothole_passes = int(s.get("potholeMinPasses", 2))
    self.slow = s.get("bumpSlowdown", True)
    # "Works below this speed": one slider per unit, and StarPilot's own unit choice says which one is read (run()
    # asks; until then, and if that fails, the lower of the two). A number is never read in the other unit.
    # "Works below this speed": one menu in km/h with the mph value beside it, the same limit in every unit
    limit = re.match(r"([0-9]{2,3}) km/h", self.choice(s, "bumpMax", "70 km/h (43 mph)", lower=False))
    self.metric, self.vmax, self.fast = True, (min(max(int(limit.group(1)), 30), 130) if limit else 70) * KPH, False
    self.hole_slow = s.get("potholeSlowdown", False) is True
    self.hole_speed = self.number(s, "potholeSpeedKph", 30, 20, 50) * KPH
    # the present stretch of slowing for potholes: its first pothole, where it last slowed the car, where and how
    # fast the last slowed pothole was passed, where the last known pothole was passed, and "given up"
    self.hole = dict(run=None, active=-1e9, last=None, last_v=0.0, seen=-1e9, quit=False)
    self.bump_passes = int(s.get("bumpMinPasses", 1))
    self.fallback = s.get("bumpFallbackKph", 20) * KPH
    self.braking = BRAKING.get(s.get("bumpBraking"), 0.4)
    self.comfort = COMFORT.get(s.get("bumpComfort"))
    storage = getattr(context, "storage", None)
    self.store = core.SpotStore(str(storage) + ".spots.json" if storage else None).load()
    self.lock = threading.Lock()
    self.bump = core.BumpDetector(SWING.get(s.get("bumpSensitivity"), 3.0))
    self.jolt = core.JoltDetector(LEARN_PEAK)
    self.fixes = deque(maxlen=60)
    self.trail = deque(maxlen=70)          # breadcrumbs every 5 m: (time, odometer m, lat, lon, heading, speed)
    self.odo, self.last_now, self.note = 0.0, 0.0, ""
    self.searched, self.found, self.learn_errors, self.done = 0.0, (None, None), 0, {}
    self.jolts, self.bump_times = [], deque(maxlen=8)
    self.recent = deque(maxlen=160)       # every step of the last seconds: (time, odometer m, speed, system driving, lead close)
    self.events = []                     # bumps just felt: waiting for their passing speed or for a position
    self.shakes = deque(maxlen=20)        # (time, peak) of every recent shake, for the comfort check
    self.gravity = [0.0, 0]              # sum and count of the vertical axis, to check the sensor layout
    self.layout_ok = None
    self.drive, self.driving, self.started = self.drive_id(), False, False
    self.requests = deque()              # drive start/end asked for by handle(); applied by the sensor thread
    self.gps_clock = None                # GPS time minus this process's monotonic clock, once there was a fix
    self.trip_odo, self.step_errors, self.step_error = 0.0, 0, ""
    self.hook = {}                       # "plan" / "sound" -> (time received, state bits) from the hooks
    self.trouble, self.trip_at = {}, time.monotonic()   # what is wrong with a hook on this drive; kept for the card after it
    self.watch, self.judged, self.felt = {}, set(), {}   # spots being driven over; judged this drive; id -> time felt
    self.bad_fix = -1e9                  # sensor time of the last GPS dropout (no fix, accuracy over 5 m, or a gap)
    # Turning rate from the gyro's vertical axis. It has a steady offset of about 1 deg/s, learned at standstill and
    # from the GPS heading: raw = integral of the axis, num/den = offset, heading = integral with the offset removed.
    self.yaw = dict(raw=0.0, num=0.0, den=0.0, prev=None, last=None, up=1.0)
    self.heading = 0.0
    self.resume = self.promote = self.carry = None    # (time, target) lost while slowing; (time, spot id) of a second bump already slowing
    self.seq, self.voice_left, self.voice_packet = 0, 0, None
    self.voice_kind, self.spoke, self.new_bump, self.new_hole = VOICE_POTHOLE, -1e9, None, None
    if self.store.zones:
      self.store.zones, self.store.dirty = [], True    # private zones are gone (0.6.1): not used, dropped at the next save
    self.announced = {}
    self.target = None                   # bump being approached: dict(spot, armed, refused, vmin, system, lead)
    self.stats = dict(bumps=0, potholes=0, warned=0, asked=0, slowed=0, refused=0)
    self.road, self.card, self.status, self.error = "", "None ahead", "Starting", ""
    self.seen, self.inputs_ok = {}, True  # topic -> (its last stamp, when that stamp was first seen); all of them fresh
    self.review, self.saved_at, self.save_errors, self.faults = 0, time.monotonic(), 0, 0
    self.acting_since = time.monotonic()
    self.shared = os.path.dirname(self.store.path) if self.store.path else None   # ZeroG's storage folder
    self.export_due, self.requests_done, self.requests_bad = True, 0, 0
    self.clips = bool(s.get("roadClips", False))
    self.frame = None                    # newest picture of the road recording: (its time, segment, number in the file, received)
    self.route, self.route_tries = None, 0
    self.passes, self.passes_due = {}, False   # spot id -> [route, segment, picture, speed, clock time] of its last felt pass
    self.clip_text, self.clip_read = "", -1e9
    choice = s.get("mappedBumps", "Voice only")
    self.mapmode = MAPPED_MODES.get(choice, "off") if type(choice) is str else "off"
    self.mapfile, self.mapstamp, self.maptiles, self.mapstore, self.mapchecked = None, None, {}, None, -1e9
    self.passed = {}                     # mapped bumps passed lately: id -> [lat, lon, heading, time of day]
    self.backup_due = True               # the copy under the fixed name is written on the first parked check
    self.earlier = None                  # summary of a copy from an earlier install that can be taken over
    self.upload = None                   # the uploaded copy being offered: dict(stamp, seen, sha, doc, sums)
    self.copy_note, self.copy_checked = "", -1e9
    self.job = None                      # reading, checking and merging a copy take too long for one call: a thread does it
    self.before = self.store.path + ".before" if self.store.path else None   # the list from before the last restore
    self.idle, self.running_fd = False, None
    self.claim()
    if self.mapmode != "off" and not self.idle:
      self.passed_in()
    self.thread = threading.Thread(target=self.run, daemon=True)
    self.thread.start()

  def claim(self):
    """Only one Road Spots may work on a device. The same package installed from two sources gets two workers;
    both would send every warning and slowdown. The first holds a lock on a file in the storage folder for as
    long as it lives; one that cannot get it stays idle and says so."""
    if not self.shared:
      return
    try:
      import fcntl
      os.makedirs(self.shared, mode=0o700, exist_ok=True)
      fd = os.open(os.path.join(self.shared, RUNNING_NAME), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
      try:
        fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)   # held by the process: ZeroG runs every worker in its own
        self.running_fd = fd
      except OSError:
        os.close(fd)
        self.idle = True
    except (OSError, ImportError):
      pass                                 # no lock to be had: work as before

  # ---- filters the user controls
  def pothole_ok(self, s):
    return s["kind"] == core.POTHOLE and (s["conf"] == 1 or (s["n"] >= self.pothole_passes and s["peak"] >= self.min_peak))

  @staticmethod
  def choice(settings, name, default, lower=True):
    value = settings.get(name, default)
    value = value if type(value) is str and len(value) <= 64 else default
    return value.lower() if lower else value

  @staticmethod
  def number(settings, name, default, low, high):
    value = settings.get(name, default)
    return float(value) if type(value) in (int, float) and low <= value <= high else float(default)

  def bump_ok(self, s):
    if s.get("mapped"):
      return bool(s.get("paths")) and not self.shadowed(s)    # a list is only loaded when its menu is not "Off"
    if s["kind"] != core.BUMP:
      return False
    if self.mapstore is not None and s["conf"] == 0 and bool(s.get("map")) != self.in_list(s):
      # the mark "also in the downloaded list" follows the list that is loaded now (the car is near this bump)
      if s.pop("map", None) is None:
        s["map"] = 1
      self.store.dirty = True
    return not self.bump_wait(s)

  def in_list(self, s):
    """Is there a bump of the downloaded list at learned spot s (same place and direction)?"""
    store = self.mapstore
    return store is not None and any(core.bdiff(m["hdg"], s["hdg"]) <= store.HEADING
                                     and math.hypot(*core.offset_m(m["lat"], m["lon"], s["lat"], s["lon"])) <= store.RADIUS
                                     for m in store.near(s["lat"], s["lon"]))

  def bump_wait(self, s):
    """Why the car does not slow for bump s yet, in the words the review page shows; "" when it does.
    A bump without a stored approach would also match a road beside its own. Only a speed set for this one bump
    overrules the driver's own fast pass; the setting for every bump does not."""
    if not s.get("paths"):
      return "not slowed for: no approach stored yet"
    if self.store.held(s):
      return "not slowed for: from a copy, not felt here yet"
    # in the downloaded list and felt here once: two independent signs, no further drives needed
    if s["conf"] != 1 and not (s.get("map") and self.mapmode == "felt" and self.mapfile is not None and self.mapfile.ok):
      more = max(self.bump_passes - self.store.bump_drives(s), self.store.waits(s))
      if more > 0:
        return "not slowed for: needs %d more drive%s" % (more, "" if more == 1 else "s")
    if self.store.driver_fast(s) and not self.store.own_speed(s):
      return "not slowed for: you pass at " + self.speed_text(s["v"])
    if self.store.quiet(s):
      return "not slowed for: not felt lately"
    return ""

  def hole_ok(self, s):
    """A pothole the car may slow for: one that would be announced, with a stored approach."""
    return self.hole_slow and bool(s.get("paths")) and self.pothole_ok(s) and not self.store.held(s)

  def pass_speed(self, s):
    """The speed to cross spot s at. A pothole: the speed set for it, else the setting; never the driver's
    last speed there, since drivers steer around holes."""
    if s["kind"] == core.BUMP:
      return self.bump_speed(s)
    return min(max(self.store.own_speed(s) or self.hole_speed, 8 * KPH), 50 * KPH)

  def slows(self, s):
    if s.get("mapped"):
      return False                           # a bump of a downloaded list is never slowed for; see MAPPED_MODES
    return self.slow if s["kind"] == core.BUMP else self.hole_slow

  def says(self, s):
    """Is "Speed bump ahead" said for bump s? A learned one: the switch. One from a downloaded list: always
    (a list is only loaded when its menu is not Off)."""
    return True if s.get("mapped") else self.bump_voice

  def shadowed(self, m):
    """A bump of the downloaded list counts once, and what this car learned or its user decided wins: it is left
    out where the learned list has a spot the user decided about (confirmed, removed, also as a pothole), a bump
    that already counts, or a bump the driver passes fast."""
    for t in self.store.near(m["lat"], m["lon"]):
      if (core.bdiff(t["hdg"], m["hdg"]) <= self.store.HEADING
          and math.hypot(*core.offset_m(t["lat"], t["lon"], m["lat"], m["lon"])) <= self.store.RADIUS):
        if t["conf"] != 0 or (t["kind"] == core.BUMP and (not self.bump_wait(t) or (self.store.driver_fast(t) and not self.store.own_speed(t)))):
          return True
    return False

  def speed_text(self, v):
    return "%d km/h" % round(v / KPH) if self.metric else "%d mph" % round(v / MPH)

  def dist_text(self, d):
    return "%d m" % (round(d / 10) * 10) if self.metric else "%d ft" % (round(d / 0.3048 / 50) * 50)

  def bump_speed(self, s):
    own = self.store.own_speed(s)          # set by the user for this bump: before everything else, never changed here
    v = own or s.get("v") or self.fallback   # a learned speed above 40 km/h is cut to 40 below
    if not own and self.comfort and s.get("vc"):
      v = min(v, s["vc"])
    return min(max(v, 8 * KPH), 40 * KPH)

  def speed_from(self, s):
    """Where bump_speed() takes its value from, in the words the review page shows."""
    if self.store.own_speed(s):
      return "set by you"
    return "learned" if s.get("v") else "default"

  @staticmethod
  def drive_id():
    # The device clock starts at the same old date on every boot until it is synced, so the time alone can repeat.
    return "%d-%s" % (time.time(), os.urandom(3).hex())

  def wall(self):
    """Time of day for the spot file: GPS time once there was a fix, else the device clock; never earlier than
    the newest time already in the file."""
    t = time.monotonic() + self.gps_clock if self.gps_clock is not None else time.time()
    self.store.clock = max(self.store.clock, t)
    return self.store.clock

  def catch_up(self):
    while self.requests:
      self.trip(self.requests.popleft())

  # ---- sensor thread
  def run(self):
    if self.idle:
      return
    try:
      from openpilot.cereal import messaging
      acc = messaging.sub_sock("accelerometer", conflate=False)
      gyr = messaging.sub_sock("gyroscope", conflate=False)
      topics = ["gpsLocationExternal", "carState", "carControl", "selfdriveState", "radarState", "deviceState"]
      sm = messaging.SubMaster(topics, ignore_avg_freq=topics)
      pubs = (messaging.pub_sock(VOICE_CHANNEL), messaging.pub_sock(SLOW_CHANNEL))
      back = {}
      try:
        back = {"plan": messaging.sub_sock(PLAN_CHANNEL, conflate=True), "sound": messaging.sub_sock(SOUND_CHANNEL, conflate=True)}
      except Exception:
        self.hook = None                   # no way back from the hooks on this build: nothing is said about them
      video = None
      if self.clips:
        try:
          video = messaging.sub_sock(VIDEO_TOPIC, conflate=True)
        except Exception:
          video = None                     # no such message on this build: no clips, everything else as usual
      self.status = "Running"
      try:
        from openpilot.common.params import Params
        if (self.slow or self.hole_slow) and not Params().get_bool("UseStarPilotLongitudinalPlanner"):
          self.note = "Slowdown needs StarPilot's longitudinal planner, which is off"
      except Exception:
        pass
      try:
        from openpilot.common.params import Params
        metric = Params().get_bool("IsMetric")
        if type(metric) is bool:
          self.metric = metric
      except Exception:
        pass                               # unit unknown: texts in km/h
      failures = 0
      while True:
        start = time.monotonic()
        try:
          self.catch_up()                    # only this thread starts and ends a drive while it is alive
          sm.update(0)
          if sm.updated["deviceState"]:
            self.trip(bool(sm["deviceState"].started))   # also right after a worker restart mid-drive
          gyro, accel = messaging.drain_sock(gyr), messaging.drain_sock(acc)
          self.hear(back)
          if self.driving:
            self.hooks_check()
          if self.driving:
            if video is not None and not self.picture(video, messaging):
              video = None
            self.step(sm, gyro, accel, pubs)
          elif self.voice_left:                # "Test voice" in Galaxy while parked
            self.voice_left -= 1
            pubs[0].send(VOICE.pack(time.monotonic_ns(), self.seq, self.voice_kind))
          failures = 0
        except Exception as error:
          # One bad pass must not end learning and warnings for the whole boot. Whatever was being approached
          # is dropped and the planner hook is told to forget it; the next pass starts clean.
          failures += 1
          self.step_errors, self.step_error = self.step_errors + 1, type(error).__name__
          tg, self.target, self.found = self.target, None, (None, None)
          if self.slow or self.hole_slow:
            try:
              pubs[1].send(SLOW.pack(time.monotonic_ns(), tg["spot"]["id"] if tg else 0, 0.0, 0.0, 0.0))
            except Exception:
              pass
          if failures >= 20:
            raise
        time.sleep(max(0.0, (0.05 if self.driving else 0.1 if self.voice_left else 1.0) - (time.monotonic() - start)))
    except Exception as error:           # the worker stays alive for Galaxy; driving falls back to stock
      self.status, self.error = "Stopped", type(error).__name__

  def hear(self, back):
    """Reads what the hooks sent. Any fault here ends the listening for this boot and nothing else: the cards
    then say nothing about the hooks, as before 0.5.0."""
    try:
      for name, sock in back.items():
        packet = sock.receive(non_blocking=True)
        if packet is not None and len(packet) == STATE.size and self.hook is not None:
          self.hook[name] = (time.monotonic(), STATE.unpack(packet)[1])
    except Exception:
      back.clear()
      self.hook, self.trouble = None, {}

  def hooks_check(self):
    """What the hooks said about themselves, as a line for the cards. Silence counts only HOOK_WAIT_S into a
    drive; the planner hook is only expected while the system controls speed (it is not asked otherwise on some
    builds). A line stays until the next drive starts, so Galaxy still shows it after parking."""
    if self.hook is None:
      return
    now = time.monotonic()
    late = now - self.trip_at > HOOK_WAIT_S
    for name, wanted in (("sound", self.voice or self.saved_voice or self.bump_voice or self.hole_saved_voice),
                         ("plan", (self.slow or self.hole_slow) and not self.note)):
      if not wanted:
        continue
      got = self.hook.get(name)
      live = got is not None and now - got[0] <= 5.0
      if name == "sound":
        if live and not got[1] & SOUND_OK:
          self.trouble[name] = "Voice is off: the sound part failed"
        elif live and ((self.voice and not got[1] & SOUND_POTHOLE) or (self.saved_voice and not got[1] & SOUND_SAVED) or (self.hole_saved_voice and not got[1] & SOUND_HOLE_SAVED)
                       or (self.bump_voice and not got[1] & SOUND_AHEAD)):
          self.trouble[name] = "A voice phrase could not be loaded"
        elif live:
          self.trouble.pop(name, None)
        elif late and got is None:
          self.trouble[name] = "No word from the sound part: voice may be off"
      else:
        acting = bool(self.recent) and self.recent[-1][3] and now - self.acting_since > 5.0
        if live and got[1] & PLAN_DEAD:
          self.trouble[name] = "NOT slowing: the planner part failed. Restart the device"
        elif live:
          self.trouble.pop(name, None)
        elif late and acting:
          self.trouble[name] = "No word from the planner part: may NOT be slowing"

  def limiting(self):
    """Did the planner hook say within the last 1.5 s that it is lowering the speed? None = it says nothing."""
    got = self.hook.get("plan") if self.hook else None
    if got is None or time.monotonic() - got[0] > 1.5:
      return None
    return bool(got[1] & PLAN_LIMITING) and not got[1] & PLAN_DEAD

  def picture(self, video, messaging):
    """Remembers which picture the road recording is at. False ends it for this boot; nothing else is touched."""
    try:
      m = messaging.recv_one_or_none(video)
      if m is not None:
        i = getattr(m, VIDEO_TOPIC)
        self.frame = (i.timestampEof / 1e9, int(i.segmentNum), int(i.segmentId), time.monotonic())
      return True
    except Exception:
      self.frame = None
      return False

  def pointer(self, t):
    """Where sensor time t is in the recording, or None. Never raises."""
    try:
      f = self.frame
      if not self.clips or f is None or time.monotonic() - f[3] > 1.0 or not -1.0 <= f[0] - t <= 6.0:
        return None
      if self.route is None:
        if self.route_tries >= 5:
          return None
        self.route_tries += 1
        from openpilot.common.params import Params
        name = Params().get("CurrentRoute")
        name = name.decode("ascii", "replace") if isinstance(name, (bytes, bytearray)) else name
        if not isinstance(name, str) or not ROUTE_FORM.match(name):
          return None
        self.route = name
      n = f[1] * VIDEO_FRAMES + f[2] - int(round((f[0] - t) * VIDEO_FPS))
      if n < 0 or f[1] < 0 or not 0 <= f[2] < VIDEO_FRAMES + 40:
        return None
      speed = min(self.recent, key=lambda r: abs(r[0] - t))[2] if self.recent else 0.0
      return [self.route, n // VIDEO_FRAMES, n % VIDEO_FRAMES, round(float(speed), 1), int(self.wall() - max(0.0, f[0] - t))]
    except Exception:
      return None

  def note_pass(self, spot, where):
    if where is not None and spot is not None and spot.get("conf") != -1:
      with self.lock:
        self.passes[spot["id"]] = where
        self.passes_due = True

  def step(self, sm, gyro, accel, pubs):
    if sm.updated["gpsLocationExternal"]:
      g = sm["gpsLocationExternal"]
      stamp = getattr(g, "unixTimestampMillis", 0) / 1000.0
      if g.hasFix and stamp > 1.7e9:        # a real date, not an empty field
        self.gps_clock = stamp - time.monotonic()
      at = sm.logMonoTime["gpsLocationExternal"] / 1e9
      usable = core.fix_ok(g.hasFix, g.horizontalAccuracy, 0.0)
      if not usable or (self.fixes and at - self.fixes[-1][0] > 1.0):
        self.bad_fix = at
      y = self.yaw
      steady = usable and g.horizontalAccuracy <= CLEAN_M and g.speed >= 5.0
      if steady and y["prev"] is not None and 0.0 < at - y["prev"][0] <= 0.5:
        y["num"] += y["raw"] - y["prev"][2] + y["up"] * core.sdiff(g.bearingDeg, y["prev"][1])
        y["den"] += at - y["prev"][0]
        if y["den"] > 120.0:                # forget slowly: the offset drifts with temperature
          y["num"], y["den"] = y["num"] / 2.0, y["den"] / 2.0
      if not steady or y["prev"] is None or at > y["prev"][0]:
        y["prev"] = (at, g.bearingDeg, y["raw"]) if steady else None
      self.fixes.append((at, g.latitude, g.longitude, g.bearingDeg, g.speed, bool(g.hasFix), g.horizontalAccuracy))
    now = max(sm.logMonoTime["carState"], sm.logMonoTime["gpsLocationExternal"]) / 1e9
    cs = sm["carState"]
    v = cs.vEgo if sm.alive["carState"] else 0.0
    for m in accel:
      a = m.accelerometer.acceleration.v
      if len(a) != 3:
        continue
      if self.layout_ok is None:
        self.gravity[0] += a[0]; self.gravity[1] += 1
        if self.gravity[1] >= 500:
          self.layout_ok = abs(self.gravity[0] / self.gravity[1]) > 7.0   # gravity on x: pitch is gyro y, turning is gyro x
          self.yaw["up"] = 1.0 if self.gravity[0] > 0 else -1.0
      peak = self.jolt.update(m.logMonoTime / 1e9, a[0], a[1], a[2])
      if peak is not None:
        self.shakes.append((m.logMonoTime / 1e9, peak))
        if peak >= LEARN_PEAK:               # every shake is learned; the strength setting only filters warnings
          self.jolts.append((m.logMonoTime / 1e9, peak))
    if self.layout_ok:
      y = self.yaw
      for m in gyro:
        r = m.gyroscope.gyroUncalibrated.v
        if len(r) == 3:
          t = m.logMonoTime / 1e9
          if y["last"] is not None and 0.0 < t - y["last"] < 0.1:
            span = t - y["last"]
            turn = math.degrees(r[0]) * span
            y["raw"] += turn
            if v < 0.05:
              y["num"] += turn; y["den"] += span
            if y["den"] >= 10.0:              # measured on the comma 4: heading rises when this axis is negative
              self.heading -= y["up"] * (turn - y["num"] / y["den"] * span)
          y["last"] = t
          hit = self.bump.update(t, r[1])
          if hit is not None:
            self.bump_times.append(hit[1])
            self.detected(core.BUMP, hit[1], hit[0])
    # a shake that belongs to a bump is not a pothole: wait 2.5 s before deciding
    while self.jolts and self.jolts[0][0] < now - 2.5:
      t, peak = self.jolts.pop(0)
      if not any(abs(t - b) < 2.0 for b in self.bump_times):
        self.detected(core.POTHOLE, t, peak)
    self.lookahead(sm, now, v, pubs)

  def position(self, t):
    """Position, heading, speed at sensor time t, advanced for GPS lag, and whether the fix is clean (good accuracy,
    not just after a dropout). None without a trustworthy fix."""
    fix = None
    for f in reversed(self.fixes):
      fix = f
      if f[0] <= t:
        break
    if fix is None or not core.fix_ok(fix[5], fix[6], abs(t - fix[0])) or fix[4] < 3.0:
      return None
    lat, lon = core.advance(fix[1], fix[2], fix[3], fix[4] * (t - fix[0] + core.GPS_LAG_S))
    return lat, lon, fix[3], fix[4], fix[6] <= CLEAN_M and fix[0] - self.bad_fix >= CLEAN_S

  def odo_at(self, t):
    """Odometer reading at sensor time t."""
    for when, odo, v, _, _ in reversed(self.recent):
      if when <= t:
        return odo + v * min(t - when, 0.5)
    return self.recent[0][1] if self.recent else self.odo

  def approach_path(self, t, at=None):
    """Where the car was 50, 100 ... 250 m before sensor time t, from the breadcrumb trail. Only breadcrumbs with a
    clean position are used: a point recorded just after a GPS dropout can lie a lane or more beside the road."""
    if not self.trail:
      return None
    if at is None:
      at = self.trail[-1][1] - self.trail[-1][5] * max(0.0, self.trail[-1][0] - t)   # odometer at the event
    clean = [c for c in self.trail if c[6]]
    if not clean:
      return None
    path = []
    used = set()
    for back in (50, 100, 150, 200, 250):
      # the clean breadcrumb nearest to this distance; up to 20 m off is better than no point at all there
      crumb = min(clean, key=lambda c: abs(c[1] - (at - back)))
      if abs(crumb[1] - (at - back)) <= 20.0 and crumb[1] not in used and at - crumb[1] >= 25.0:
        used.add(crumb[1])
        path.append([round(at - crumb[1]), round(crumb[2], 6), round(crumb[3], 6), round(crumb[4])])
    return path or None

  def detected(self, kind, t, strength):
    if not self.learn:
      return
    p = self.position(t)
    speed = min(self.recent, key=lambda r: abs(r[0] - t))[2] if self.recent else None   # the car's own speed then
    if kind == core.BUMP and (p[3] if speed is None and p else speed or 0.0) > self.vmax:
      return                               # above "works below this speed" no bump is learned or refreshed
    event = dict(t=t, strength=strength, spot=None, speed=None, timed=False, held=None) if kind == core.BUMP else None
    if p is None:
      # A bump crossed at walking pace has no trustworthy GPS heading. Keep it until the car is back at speed:
      # the place is then worked out between the last good position before it and the first one after it.
      before = next((c for c in reversed(self.trail) if c[0] <= t), None)
      if event is None or before is None:
        return
      odo = self.odo_at(t)
      if not (0.0 <= odo - before[1] <= SLOW_REACH_M and t - before[0] <= SLOW_WAIT_S):
        return
      event["held"] = dict(before=before, odo=odo, path=self.approach_path(t, odo), where=self.pointer(t), v=speed)
      self.events.append(event)
      del self.events[:-4]
      after = next((c for c in self.trail if c[0] > t), None)
      if after is not None:
        self.settle(event, after)
      return
    spot = self.learned(kind, p[0], p[1], p[2], strength, self.approach_path(t), t, speed if speed is not None else p[3])
    if self.clips:
      self.note_pass(spot, self.pointer(t))
    if event is not None and spot is not None:
      event["spot"] = spot
      self.events.append(event)
      del self.events[:-4]

  def learned(self, kind, lat, lon, hdg, strength, path, t=None, v=None):
    try:
      with self.lock:
        first = self.store.next_id
        counted = {s["id"] for s in self.store.near(lat, lon) if self.pothole_ok(s)} if kind == core.POTHOLE else ()
        holes = {s["id"] for s in self.store.near(lat, lon) if s["kind"] == core.POTHOLE} if kind == core.BUMP else ()
        spot = self.store.observe(kind, lat, lon, hdg, strength, self.drive, now=self.wall(), path=path, v=v)
        self.felt[spot["id"]] = self.last_now
        if kind == core.BUMP and spot["kind"] == core.BUMP and "map" not in spot and self.in_list(spot):
          spot["map"] = 1
        if t is not None and kind == core.BUMP and spot["kind"] == core.BUMP and (spot["id"] >= first or spot["id"] in holes):
          self.new_bump = t                # a bump that was not known before, or was known as a pothole until now:
                                           # lookahead() may say so
        if t is not None and kind == core.POTHOLE and spot["conf"] == 0 and spot["id"] not in counted and self.pothole_ok(spot):
          self.new_hole = t                # a pothole that counts for a warning from now on (enough drives, strong
                                           # enough): said once, not at the first shake
    except Exception:
      self.learn_errors += 1               # a fault while learning must never stop warnings and slowdowns
      return None
    self.stats["bumps" if kind == core.BUMP else "potholes"] += 1
    return spot

  def settle(self, event, after):
    """A held bump and the first good position after it. It is stored only if the car went straight on:
    same heading, no sideways step, and as far as the odometer says. A turn or a parking move is dropped."""
    held, event["held"] = event["held"], None
    before = held["before"]
    total = after[1] - before[1]
    if total < 1.0 or after[1] - held["odo"] > SLOW_REACH_M:
      return
    along, across = core.along_across(before[2], before[3], before[4], after[2], after[3])
    if core.bdiff(after[4], before[4]) > 20.0 or abs(across) > 6.0 or abs(along - total) > max(6.0, 0.25 * total):
      return
    part = min(1.0, max(0.0, (held["odo"] - before[1]) / total))
    event["spot"] = self.learned(core.BUMP, before[2] + part * (after[2] - before[2]), before[3] + part * (after[3] - before[3]),
                                 before[4], event["strength"], held["path"], event["t"], held.get("v"))
    self.note_pass(event["spot"], held.get("where"))

  def follow_up(self, now):
    """Finish the bumps just felt: the driver's passing speed (slowest from 2 s before to 1 s after, only when the
    driver set the speed all that time and no car was close ahead), and held bumps that ran out of road or time."""
    keep = []
    for e in self.events:
      if not e["timed"] and now >= e["t"] + 1.0:
        e["timed"] = True
        window = [r for r in self.recent if e["t"] - 2.0 <= r[0] <= e["t"] + 1.0]
        if window and not any(r[3] or r[4] for r in window):
          e["speed"] = min(r[2] for r in window)
      if e["held"] is not None and (self.odo - e["held"]["odo"] > SLOW_REACH_M + 5.0 or now - e["t"] > SLOW_WAIT_S):
        continue                           # never came back to speed on a straight line: not stored
      if e["timed"] and e["held"] is None:
        spot = e["spot"]
        if e["speed"] is not None and spot is not None and spot["kind"] == core.BUMP and spot["conf"] != -1:
          with self.lock:
            self.store.manual_speed(spot, e["speed"], self.drive)
        continue
      keep.append(e)
    self.events = keep

  def lookahead(self, sm, now, v, pubs):
    p = self.position(now)
    mono = time.monotonic_ns()
    dt = min(1.0, max(0.0, now - self.last_now)) if self.last_now else 0.0
    self.last_now = now
    self.odo += v * dt
    cs, lead = sm["carState"], sm["radarState"].leadOne
    # Frozen inputs (0.5.0): the car's and the control state are only believed while their messages keep coming.
    # A stamp that has not changed for STALE_S, or a feed the bus calls dead, means the values here are old; then
    # nothing is asked of the planner and a running slowdown is cancelled, as if the driver had taken over. (A
    # missing GPS position alone is handled further down, as before: the car's own speed carries on for a while.)
    real = time.monotonic()
    ok = True
    for topic in ("carState", "carControl", "selfdriveState"):
      stamp = sm.logMonoTime.get(topic)
      if stamp is None:
        continue                           # a bus that does not say: nothing to judge by
      last = self.seen.get(topic)
      if last is None or last[0] != stamp:
        self.seen[topic] = last = (stamp, real)
      if real - last[1] > STALE_S or sm.alive.get(topic, True) is False:
        ok = False
    self.inputs_ok = ok
    acting = bool(ok and sm["selfdriveState"].enabled and sm["carControl"].longActive and not cs.gasPressed and not cs.brakePressed)
    if acting and not (self.recent and self.recent[-1][3]):
      self.acting_since = time.monotonic()
    self.recent.append((now, self.odo, v, acting, bool(lead.present and lead.dRel < 25.0)))
    # "Works below this speed", on the car's real speed, with a latch: above the limit is "fast", and it stays
    # fast until the car is clearly below it, so cruising at the limit does not switch back and forth.
    if v > self.vmax:
      self.fast = True
    elif v < self.vmax - MAX_BACK:
      self.fast = False
    if self.events:
      self.follow_up(now)
    pothole = bump = None
    # The store is searched when a new GPS position came in, 5 times a second at most. In between, the last
    # result is carried forward by the distance driven; the bump being approached is still tracked every step.
    search = p is not None and (now - self.searched >= 0.2 or now < self.searched)
    if not search and p is not None:
      pothole, bump = ((x[0] - v * dt, x[1]) if x else None for x in self.found)
      self.found = (pothole, bump)
    if p is not None:
      if not self.started:
        self.started = True
      if not self.trail or self.odo - self.trail[-1][1] >= 5.0:
        self.trail.append((now, self.odo, p[0], p[1], p[2], v, p[4]))
        for e in self.events:
          if e["held"] is not None and e["t"] < now:
            self.settle(e, self.trail[-1])
      if search:
        self.searched = now
        # look far enough for the chosen braking strength (the store search reaches about 250 m)
        reach = (v * v - (8 * KPH) ** 2) / (2.0 * self.braking) + 5.0 + 2.0 * v
        # not the bump being approached (it is tracked below), nor one that was just driven over
        self.done = {k: x for k, x in self.done.items() if now - x[0] < 30.0 and self.odo - x[1] < 30.0}
        skip = set(self.done)
        if self.target is not None:
          skip.add(self.target["spot"]["id"])
        # While a spot is being approached, the second place is for the nearest spot the car SLOWS for (0.6.1):
        # a spot that is only announced (a bump of the downloaded list, or a learned bump with its slowdown
        # switched off) must never keep one the car slows for out of sight, however many lie before it.
        second = self.bump_ok if self.target is None else (lambda s: self.slows(s) and self.bump_ok(s))
        with self.lock:
          both = self.store if self.mapstore is None else Both(self.store, self.mapstore)
          pothole, bump = core.ahead_both(both, p[0], p[1], p[2], v, self.pothole_ok, second,
                                          bump_horizon=min(250.0, max(150.0, reach)), skip=skip,
                                          hole_ok=self.hole_ok if self.hole_slow else None)
        self.found = (pothole, bump)
        if self.learn and p[4]:
          with self.lock:
            for d, s in core.passing(self.store, p[0], p[1], p[2]):
              if s["id"] not in self.watch and s["id"] not in self.judged:
                self.watch[s["id"]] = dict(spot=s, at=self.odo + d, set=now, lo=v, hi=v, cross=None, v=v)
    else:
      self.found = (None, None)
    if self.watch:
      self.clean_passes(now, v)
    # "Speed bump saved": once, for a bump stored just now that was not known before. Only information, so it gives
    # way: not while another voice packet is going out, not right after a pothole warning, not late. A pothole
    # warning that falls due in this same step (below) replaces it.
    if self.new_bump is not None:
      felt, self.new_bump = self.new_bump, None
      if self.saved_voice and not self.voice_left and 0.0 <= now - felt <= SAVED_MAX_S and now - self.spoke > SAVED_QUIET_S:
        self.seq += 1
        self.voice_left = 4
        self.voice_kind = VOICE_SAVED
    # "Pothole saved": the same rules, and it gives way to "Speed bump saved" of the same moment
    if self.new_hole is not None:
      felt, self.new_hole = self.new_hole, None
      if self.hole_saved_voice and not self.voice_left and 0.0 <= now - felt <= SAVED_MAX_S and now - self.spoke > SAVED_QUIET_S:
        self.seq += 1
        self.voice_left = 4
        self.voice_kind = VOICE_HOLE_SAVED
    if self.hole_slow:
      # A stretch of slowing for potholes ends when the car has not been slowed for one for HOLE_HOLD_M. One that
      # goes on for ROUGH_MAX_M is given up: no slowing for potholes until ROUGH_FREE_M without a known one.
      h = self.hole
      if h["run"] is not None:
        if self.odo - h["active"] > HOLE_HOLD_M:
          h["run"] = None
        elif self.odo - h["run"] > ROUGH_MAX_M:
          h.update(run=None, quit=True)
      if h["quit"] and self.odo - h["seen"] > ROUGH_FREE_M:
        h["quit"] = False
      if h["last"] is not None and self.odo - h["last"] > HOLE_HOLD_M:
        h["last"] = None
    # "Speed bump ahead" (0.5.0, optional): for the bump being approached, whoever controls the speed, at the
    # pothole warning time or when the slowdown for it begins to act, whichever is earlier. Only bumps the car
    # would slow for (enough drives, stored approach, not one the driver passes fast), not above the package's
    # speed limit. It shares the 10 s gap with the pothole warning and comes first when both are due.
    tg = self.target
    # A bump that is refused as too close to slow for is said at once: the driver has to do it.
    # A bump of a downloaded list that lies round a corner (a side street just off the road the car is on) is only
    # said once the car heads its way: nobody has driven that approach, so going straight on is as likely.
    if (tg is not None and tg["spot"]["kind"] == core.BUMP and self.says(tg["spot"]) and not self.fast and tg["d"] > 5.0
        and not (tg["spot"].get("mapped") and core.bdiff(tg["cur"], tg["spot"]["hdg"]) > CORNER_DEG)
        and (tg["d"] <= self.warn_s * v or tg.get("bit") or (tg["refused"] and tg["acting"])) and now - self.announced.get(("b", tg["spot"]["id"]), -1e9) > 60.0
        and not 0.0 <= now - self.spoke < POTHOLE_GAP_S and v >= 3.0):
      self.announced[("b", tg["spot"]["id"])] = now
      self.seq += 1
      self.voice_left = 4
      self.voice_kind, self.spoke = VOICE_AHEAD, now
      self.stats["warned"] += 1
    # voice: once per spot per pass
    if (self.voice and pothole and 5.0 < pothole[0] <= self.warn_s * v and now - self.announced.get(pothole[1]["id"], -1e9) > 60.0
        and not 0.0 <= now - self.spoke < POTHOLE_GAP_S):   # two holes close together: one warning covers both
      self.announced[pothole[1]["id"]] = now
      self.seq += 1
      self.voice_left = 4
      self.voice_kind, self.spoke = VOICE_POTHOLE, now
      self.stats["warned"] += 1
    if self.voice_left:
      self.voice_left -= 1
      pubs[0].send(VOICE.pack(mono, self.seq, self.voice_kind))   # repeated so a busy soundd still sees it in time
    # bump being approached
    tg = self.target
    if bump and (bump[1]["id"] in self.done or (tg is not None and bump[1] is tg["spot"])):
      bump = None                          # carried over from before the last search
    if tg is None and bump:
      tg = self.target = self.new_target(bump, now, p)
      bump = None
    if tg is not None:
      spot, d = tg["spot"], None
      unknown = False
      if p is not None:
        tg["cur"] = p[2]                   # the car's heading, for the corner rule
        d, way = core.match(spot, p[0], p[1], p[2])
        if d is None:
          # A bump is only found within 4 m of its learned approach. Once it is being approached, twice that
          # is still the same road: another lane than on the day it was learned, or GPS a few metres off after
          # a dropout. (Until 0.2.0 this was allowed for 6 s only; a drive in the other lane then lost the bump.)
          d, way = core.match(spot, p[0], p[1], p[2], core.HOLD_SIDE_M)
          if d is not None:
            tg["loose"] += dt
        if d is not None:
          tg["way"] = way if way is not None and way >= 0 else tg["way"]
      tg["d"] -= v * dt                    # the car's own speed carries the distance between positions
      if d is None and p is not None and not core.known(spot, tg["d"], tg["way"]):
        # Nothing was stored for this stretch of the approach (GPS was poor there when it was learned), so the
        # position cannot say "not our road". Carry on by the car's own distance while the car still heads the
        # way the learned approach does and the spot is not farther away than it should be; bounded in metres.
        expect = tg["hdg"] + core.road_turn(spot, tg["at"], tg["d"], tg["hdg"])
        straight = math.hypot(*core.offset_m(p[0], p[1], spot["lat"], spot["lon"]))
        unknown = core.bdiff(p[2], expect) <= TURN_DEG and straight <= tg["d"] + 25.0 and tg["gap_m"] <= GAP_M
      if d is not None:
        # a clean position sets the distance; a doubtful one only pulls it slowly
        tg["d"] = d if p[4] else tg["d"] + (d - tg["d"]) * min(1.0, dt / 5.0)
        tg.update(seen=now, off=0.0, blind=0.0, blind_m=0.0, gap_m=0.0, at=tg["d"], hdg=p[2], heading=self.heading)
      elif unknown:
        tg["gap_m"] += v * dt
        tg["seen"] = now
      elif p is not None:
        tg["off"] += dt if p[4] else dt / 3.0   # a usable position that is not on the approach: not our road
      else:
        # No usable position (GPS dropout, or crawling without a GPS heading) says nothing about the road.
        tg["blind_m"] += v * dt
        if v >= 3.0:
          tg["blind"] += dt
      # Without a position the gyro still shows a turn-off: compare how far the car turned with how far the
      # learned approach turns over the same stretch.
      turned = d is None and self.yaw["den"] >= 10.0 and abs(core.sdiff(self.heading - tg["heading"], core.road_turn(spot, tg["at"], tg["d"], tg["hdg"]))) > TURN_DEG
      # The pitch sensor felt the car go up and come down again near the expected place: the bump is behind
      # us, so let go now instead of waiting for GPS to say so.
      felt = [b for b in self.bump_times if b > tg["start"] and 0.0 <= now - b < 3.0]
      hole = spot["kind"] != core.BUMP     # a pothole is let go by distance: it is often steered around
      cleared = tg["d"] < 12.0 and bool(felt) and not hole
      if cleared:
        tg["felt"] = felt[-1]
      passed = cleared or tg["d"] < (-HOLE_PAST_M if hole else -15.0)
      if not passed and spot.get("mapped") and tg["d"] < -1.0 and tg["next"] is not None and 0.0 < tg["d"] + tg["next"]["gap"] <= 16.0:
        # A bump of the list just behind the car, and one the car slows for close after it: the place is handed
        # on now, so that one is the target when the car reaches it (counted, learned from, judged as always).
        passed = True
      if (passed or turned or tg["off"] > 1.0 or tg["blind"] > BLIND_S or tg["blind_m"] > BLIND_M
          or now - tg["seen"] > 30.0):
        if passed:
          self.done[spot["id"]] = (now, self.odo)
          if spot.get("mapped"):
            self.stats["mapped"] = self.stats.get("mapped", 0) + 1
            self.passed.pop(spot["id"], None)
            self.passed[spot["id"]] = [spot["lat"], spot["lon"], spot["hdg"], int(self.wall())]
            while len(self.passed) > PASSED_KEEP:
              self.passed.pop(next(iter(self.passed)))
          # "slowed" (0.5.0) is a slowdown that happened: the limit had reached the car's speed, the system drove
          # all the way, the planner hook did not say it was not limiting, and the car came down by 1 m/s or more
          # to within 1.5 m/s of the asked speed at the spot. ("asked" counts the requests, as "slowed" did before.)
          if (tg.get("bit") and tg["system"] and tg["vmin"] is not None and tg.get("v_bit") is not None and not tg.get("unlimited")
              and tg["v_bit"] - tg["vmin"] >= 1.0 and tg["vmin"] <= self.pass_speed(spot) + 1.5):
            self.stats["slowed"] += 1
        elif tg["go"]:
          self.resume = (now, tg)
        nxt = tg["next"]
        if nxt is not None and nxt["go"] and tg["d"] + nxt["gap"] > 0.0:
          self.promote = (now, nxt["spot"]["id"])
        # the spot behind this one stays the second one of whatever is approached next (see new_target)
        self.carry = (now, nxt, tg["d"] + nxt["gap"]) if nxt is not None and tg["d"] + nxt["gap"] > 0.0 else None
        self.finish_pass(tg, now)
        if hole and passed:
          h = self.hole
          h["seen"] = self.odo
          if tg.get("bit"):
            h["last"], h["last_v"] = self.odo, self.pass_speed(spot)
            if h["run"] is None:
              h["run"] = self.odo           # the first pothole of a stretch: ROUGH_MAX_M count from here
        # With a pothole in the pair (so only with "Slow down for potholes" on): when the next spot is close and
        # already being slowed for, no cancel goes out in between, so the planner never sees the limit lifted
        # for a moment; the next target carries on within a step or two.
        chain = (self.hole_slow and passed and nxt is not None and nxt["go"] and bool(tg.get("bit") or nxt.get("bit"))
                 and (hole or nxt["spot"]["kind"] != core.BUMP) and 0.0 < tg["d"] + nxt["gap"] <= HOLE_HOLD_M)
        if chain:
          v_next, ahead = self.pass_speed(nxt["spot"]), tg["d"] + nxt["gap"]
          limit = core.ramp_speed(v_next, ahead, nxt["brake"])
          if hole and nxt["spot"]["kind"] != core.BUMP:
            limit = min(limit, max(v_next, self.hole["last_v"]))     # pothole after pothole: the speed is held
          pubs[1].send(SLOW.pack(mono, nxt["spot"]["id"], 5.0 + (limit * limit - v_next * v_next) / (2.0 * nxt["brake"]), v_next, nxt["brake"]))
        elif self.slows(spot):
          pubs[1].send(SLOW.pack(mono, spot["id"], 0.0, 0.0, 0.0))  # cancel: the hook forgets this bump now
        tg = self.target = None
      else:
        # the bump after this one, so that two bumps close together are slowed for as one stretch
        nxt = tg["next"]
        if p is not None:
          if bump:
            if nxt is None or nxt["spot"] is not bump[1]:
              nxt = tg["next"] = dict(spot=bump[1], gap=0.0, go=False, miss=0.0)
            # two bumps close together on one road: the straight distance between them is steadier than two GPS
            # distances. Not when they point different ways (one of them is round a corner, 0.4.1): then the
            # straight distance says nothing about how far the second one is from the car.
            apart = math.hypot(*core.offset_m(spot["lat"], spot["lon"], bump[1]["lat"], bump[1]["lon"]))
            in_line = apart < 120.0 and bump[0] > tg["d"] and core.bdiff(spot["hdg"], bump[1]["hdg"]) <= CORNER_DEG
            nxt["gap"], nxt["miss"] = apart if in_line else bump[0] - tg["d"], 0.0
          elif nxt is not None:
            nxt["miss"] += dt
            if nxt["miss"] > 3.0:
              tg["next"] = None
        self.approach(sm, tg, v, mono, pubs)
    nearest = min([x for x in (pothole, (tg["d"], tg["spot"]) if tg and tg["d"] > 0 else bump) if x], key=lambda x: x[0], default=None)
    if nearest is None:
      self.road = self.trouble.get("plan", "")
      self.card = "NOT slowing" if self.road else "None ahead"
    else:
      nxt = tg["next"] if tg else None
      self.road = (("Bump (OpenStreetMap) " if nearest[1].get("mapped") == "OpenStreetMap" else "Bump (list) " if nearest[1].get("mapped") else "Bump ")
                   if nearest[1]["kind"] == core.BUMP else "Pothole ") + self.dist_text(nearest[0]) + (
        ": slowing to " + self.speed_text(self.pass_speed(nearest[1])) if nxt is not None and nxt["spot"] is nearest[1] and nxt["go"]
        and tg.get("bit") and tg["acting"] and "plan" not in self.trouble else self.road_state(tg if tg and tg["spot"] is nearest[1] else None))
      self.card = self.card_text(nearest[1]["kind"], nearest[0], self.road)

  def card_text(self, kind, d, state):
    """The road card. StarPilot's card has room for about 11 letters on either screen (94 px at 14 px on a
    comma 4) and cuts the rest, so: what the car does and how far. The long text (self.road) stays for the tests."""
    if "NOT slowing" in state:
      return "NOT slowing"                 # it should slow and does not: the reason is on the Galaxy card
    if self.metric:
      far = "%d m" % min(990, round(d / 10) * 10)
    else:
      feet = round(d / 0.3048 / 50) * 50
      far = "%d ft" % feet if feet < 1000 else "%.1f mi" % min(9.9, d / 1609.344)
    slowing = ": slowing to " in state or ": will slow to " in state
    return ("Slow " if slowing else "Bump " if kind == core.BUMP else "Hole ") + far

  def road_state(self, tg):
    """The second half of the road card for a bump: slowing, or not slowing and why. Short enough for a glance."""
    if tg is None or not self.slows(tg["spot"]):
      return ""
    if "plan" in self.trouble:
      return ": NOT slowing? (planner part)"
    if not self.inputs_ok:
      return ": NOT slowing (no car data)"
    if not tg["acting"]:
      return ": you drive"                 # speed control is off, or a pedal is pressed
    to = self.speed_text(self.pass_speed(tg["spot"]))
    if tg["spot"]["kind"] != core.BUMP and self.hole["quit"]:
      return ": rough road, not slowing"
    if tg.get("bit") or tg["counted"]:
      # the planner hook says every second whether it is really lowering the speed
      return ": NOT slowing (planner)" if self.limiting() is False and tg.get("under") else ": slowing to " + to
    if tg["go"]:
      return ": will slow to " + to
    if tg.get("fast"):
      return ": not slowing, above " + self.speed_text(self.vmax)
    if tg.get("held"):
      return ": after the turn"
    return ": too close to slow" if tg["refused"] else ""

  def clean_passes(self, now, v):
    """Spots the car is driving over (see core.passing): when one is 20 m and 4 s behind and was not felt, that
    is a clean pass for it, if nothing speaks against judging: GPS stayed good, the speed over the spot was within
    70-130% of the speed it was last felt at (a bump the car slows for is not judged at a speed it was never felt
    at), the car never dropped to walking pace, not above the package's speed limit for a bump,
    no slow bump still waiting for its place. Once per spot and drive."""
    for key, w in list(self.watch.items()):
      w["lo"], w["hi"] = min(w["lo"], v), max(w["hi"], v)
      if w["cross"] is None and self.odo >= w["at"]:
        w["cross"], w["v"] = now, v
      if w["cross"] is None or self.odo < w["at"] + 20.0 or now - w["cross"] < 4.0:
        if not 0.0 <= now - w["set"] <= 60.0:
          del self.watch[key]
        continue
      del self.watch[key]
      self.judged.add(key)
      s = w["spot"]
      fv = s.get("fv")
      if (self.felt.get(key, -1e9) >= w["set"] - 3.0 or self.bad_fix >= w["set"] or type(fv) not in (int, float)
          or w["lo"] < 3.0 or not 0.7 * fv <= w["v"] <= 1.3 * fv or (s["kind"] == core.BUMP and w["hi"] > self.vmax)
          or any(e["held"] is not None for e in self.events)):
        continue
      with self.lock:
        if s["conf"] == 0:
          if self.store.clean_pass(s):
            self.stats["gone"] = self.stats.get("gone", 0) + 1

  def new_target(self, bump, now, p):
    tg = dict(spot=bump[1], d=bump[0], gap=0.0, seen=now, start=now, loose=0.0, off=0.0, blind=0.0, blind_m=0.0, way=None, gap_m=0.0,
              at=bump[0], hdg=p[2], cur=p[2], heading=self.heading, refused=False, acting=False, go=False, easy=False,
              sent=False, counted=False, vmin=None, system=True, lead=False, felt=None, next=None)
    old, self.resume = self.resume, None
    if old is not None and old[1]["spot"] is bump[1] and 0.0 <= now - old[0] <= RESUME_S:
      # lost while the car was slowing for it and found again: the same approach goes on
      tg.update({k: old[1][k] for k in ("start", "counted", "vmin", "system", "lead")}, easy=True)
    first, self.promote = self.promote, None
    if first is not None and first[1] == bump[1]["id"] and 0.0 <= now - first[0] <= RESUME_S:
      tg["easy"] = True                    # the car was already slowing for it as the second bump
    carry, self.carry = self.carry, None
    if (carry is not None and carry[1]["spot"] is not bump[1] and 0.0 <= now - carry[0] <= RESUME_S and carry[2] > bump[0]
        and carry[1]["spot"]["id"] not in self.done and self.slows(carry[1]["spot"])):
      # Between the spot just passed and the one the car slows for lies another that is only announced: it is the
      # new target, and the slowdown for the one behind it goes on as it was (go, braking), not started afresh.
      nxt = tg["next"] = carry[1]
      nxt["gap"], nxt["miss"] = carry[2] - bump[0], 0.0
    return tg

  def approach(self, sm, tg, v, mono, pubs):
    cs, d = sm["carState"], tg["d"]
    acting = bool(self.inputs_ok and sm["selfdriveState"].enabled and sm["carControl"].longActive and not cs.gasPressed and not cs.brakePressed)
    was, tg["acting"] = tg["acting"], acting
    if d < 40.0:
      if not acting:
        tg["system"] = False               # the driver set the speed on this pass
      lead = sm["radarState"].leadOne
      if lead.present and lead.dRel < 25.0:
        tg["lead"] = True
    if abs(d) < 15.0:
      tg["vmin"] = v if tg["vmin"] is None else min(tg["vmin"], v)
    if not (self.slow or self.hole_slow):
      return
    cancel = SLOW.pack(mono, tg["spot"]["id"], 0.0, 0.0, 0.0)
    nxt = tg["next"]
    if not acting:
      if was or tg["sent"]:
        pubs[1].send(cancel)               # the driver took over: nothing old may be used when they let go again
      tg["go"] = tg["easy"] = tg["sent"] = False
      if nxt is not None:
        nxt["go"] = False
      return                               # packets are sent only while the system is the one driving
    # Slowing for a bump starts only when the braking it needs is within the chosen strength (with half as much
    # again as reserve); until then the bump is left to the driver. This is checked on every step, so a bump that
    # was too close at first sight is still slowed for once the car is slower. A bump the car was already slowing
    # for when GPS lost it gets a wider limit once, at the moment it is found again.
    limit = (2.5 if tg["easy"] else 1.5) * self.braking
    tg["easy"] = False
    best = None
    for c in (tg, nxt):
      if c is None:
        continue
      dc = d + c["gap"]
      if c is nxt and dc <= 0.0:
        continue
      if not self.slows(c["spot"]):
        continue                           # its own switch is off (bumps and potholes have one each)
      hole = c["spot"]["kind"] != core.BUMP
      if hole and self.hole["quit"]:
        c["go"] = False                    # hole after hole: given up for this stretch of road
        continue
      v_bump = self.pass_speed(c["spot"])
      # "Works below this speed" (0.5.0): while the car is fast (see lookahead), no slowdown starts, and one that
      # was only prepared and has not reached the car's speed yet is dropped. One that is already slowing the car
      # finishes. Not counted as refused. When the car comes back below the limit the start check below decides
      # as always, so a bump that is too close by then is left to the driver.
      if self.fast and not c.get("bit"):
        c["go"], c["held"] = False, False
        if c is tg:
          tg["fast"] = True
        continue
      if c is tg:
        tg["fast"] = False
      # Corner rule (0.4.1), for each of the two bumps by itself: while the car's heading is more than
      # CORNER_DEG from the bump's and the bump's learned approach turns that much before it (a stored point
      # nearer than the car still points elsewhere), the car may be going straight on instead: the first part
      # of the approach is shared with another road. The bump stays where it is (target or next), but slowing
      # for it does not start and it is not counted as refused until the turn is made. A sharp turn slows the
      # car anyway; the start right after it gets the wider limit once, for this bump only.
      # Room check (0.4.2). Where the stored points show the road coming round gradually it is a bend, not a
      # junction, and a car can keep its speed through it. There the bump is held only while it can still be
      # slowed for afterwards: from the stored point where the approach has turned, less a short distance for
      # noticing the turn (at least CORNER_ROOM_M in all), the bump speed must be reachable from the car's
      # present speed within the normal start limit. Worked out on every step and per bump: when the car gets
      # faster and the room runs out, slowing starts at once, as it did until 0.4.0. (At a junction, where the
      # turn lies between two stored points, the hold is as in 0.4.1: there the car slows for the corner.)
      held = False
      if not c["go"] and dc > 5.0 and core.bdiff(tg["cur"], c["spot"]["hdg"]) > CORNER_DEG:
        turn = (core.straight_from(c["spot"], tg["at"], tg["hdg"], tg["way"], CORNER_DEG) if c is tg else
                core.straight_from(c["spot"], dc, tg["cur"], None, CORNER_DEG))
        held = dc > turn
        if held and core.straight_from(c["spot"], *((tg["at"], tg["hdg"], tg["way"]) if c is tg else (dc, tg["cur"], None)), 15.0) < turn:
          # the stored points show the road coming round gradually: a bend, not a junction
          room = max(turn - CORNER_NOTICE_S * v - 5.0, CORNER_ROOM_M)
          held = (v * v - v_bump * v_bump) / (2.0 * room) <= 1.5 * self.braking
      turned, c["held"] = bool(c.get("held")) and not held, held
      if not c["go"] and not held:
        need = (v * v - v_bump * v_bump) / (2.0 * max(dc - 5.0, 1.0))
        if need <= (max(limit, CORNER_LIMIT * self.braking) if turned else limit):
          # A late start brakes steadily at what it needs (the hook accepts up to 0.9 m/s2), instead of asking
          # for the gentler ramp that already lies below the car's speed.
          c["go"], c["brake"] = True, min(0.9, max(self.braking, need))
      if c["go"]:
        ramp = core.ramp_speed(v_bump, dc, c["brake"])
        sent_d = dc
        if hole:
          # Potholes close together give one steady speed: up to HOLE_HOLD_M behind a pothole the car was slowed
          # for, the limit does not rise above that pothole's speed (or this one's, if higher). The same while
          # the pothole before this one is still the target.
          h, cap = self.hole, None
          if h["last"] is not None and self.odo - h["last"] + dc <= HOLE_HOLD_M:
            cap = max(v_bump, h["last_v"])
          if c is nxt and tg["spot"]["kind"] != core.BUMP and tg["go"] and c["gap"] <= HOLE_HOLD_M:
            first = max(v_bump, core.ramp_speed(self.pass_speed(tg["spot"]), d, tg["brake"]))
            cap = first if cap is None else min(cap, first)
          if cap is not None:
            cap = max(cap, v - self.braking * 0.05)   # a car that is faster comes down to it at the chosen braking, not in a step
          if cap is not None and cap < ramp:
            ramp = cap
            sent_d = 5.0 + (ramp * ramp - v_bump * v_bump) / (2.0 * c["brake"])   # the distance that gives this limit in the hook
        if ramp < v + 1.0:
          c["bit"] = True                  # the limit has reached the car's speed: this slowdown is running
        if c is tg:
          tg["under"] = ramp < v - 1.0     # the car is clearly faster than it should be by now
        if c is tg and not tg["counted"] and ramp < v + 1.0:
          tg["counted"] = True             # counted as asked only once the limit really reaches the car's speed
          tg["v_bit"] = v
          self.stats["asked"] += 1
        if c is tg and tg.get("under") and self.limiting() is False:
          tg["unlimited"] = True           # the hook says it is not lowering the speed although it should by now
        if hole and ramp < v + 1.0:
          self.hole["active"] = self.odo
        if best is None or ramp < best[0]:
          best = (ramp, c["spot"]["id"], sent_d, v_bump, c["brake"])
    if (self.slows(tg["spot"]) and not (tg["spot"]["kind"] != core.BUMP and self.hole["quit"])
        and not tg.get("held") and not tg.get("fast") and tg["go"] == tg["refused"]):   # the card counts a bump as refused only while the car is not slowing for it
      tg["refused"] = not tg["go"]
      self.stats["refused"] += 1 if tg["refused"] else -1
    if best is None:
      if tg["sent"]:
        pubs[1].send(cancel)
        tg["sent"] = False
      return
    tg["sent"] = True
    pubs[1].send(SLOW.pack(mono, best[1], best[2], best[3], best[4]))   # the lower of the two limits

  def finish_pass(self, tg, now):
    if tg["d"] >= 12.0 or tg["vmin"] is None or tg["spot"]["kind"] != core.BUMP:
      return                               # nothing is learned from a pass over a pothole
    with self.lock:
      spot = tg["spot"]
      if not spot.get("mapped"):
        if tg.get("felt") is not None or self.felt.get(spot["id"], -1e9) >= tg["start"]:
          self.store.unfelt(spot, True)
        elif (tg["system"] and tg["counted"] and tg["d"] < -15.0 and tg["vmin"] >= QUIET_MIN_V and self.bad_fix < tg["start"]
              and (QUIET_LEAD or not tg["lead"])):
          # The car slowed for it and drove right over it, never at walking pace, with good GPS all the way, and
          # nothing was felt. A car ahead does not keep the sensor from feeling a bump, so such a pass counts.
          self.store.unfelt(spot, False)
      if tg["lead"]:
        return                             # the speed was the other car's: nothing about speed is learned
      if spot.get("mapped"):
        # A bump of the downloaded list: nothing is stored in the list. When this car has felt it, its own record
        # of the bump learns the driver's speed as usual; the comfort rule waits until that record is the target.
        spot = next((t for t in self.store.near(spot["lat"], spot["lon"]) if t["kind"] == core.BUMP and t["conf"] >= 0
                     and core.bdiff(t["hdg"], spot["hdg"]) <= self.store.HEADING
                     and math.hypot(*core.offset_m(t["lat"], t["lon"], spot["lat"], spot["lon"])) <= self.store.RADIUS), None)
        if spot is None or tg["system"]:
          return
      if not tg["system"]:
        self.store.manual_speed(spot, tg["vmin"], self.drive)   # the driver set the speed: remember it
      elif self.comfort and tg["counted"] and not self.store.own_speed(spot) and tg.get("felt") is not None:
        # The car drove it. If it shook harder than the chosen comfort level, take this bump 10% slower next
        # time, but never below 70% of the driver's own speed (or of the fallback) and never below 10 km/h.
        shake = max((p for t, p in self.shakes if abs(t - tg["felt"]) <= 1.5), default=0.0)
        if shake >= self.comfort:
          floor = max(10 * KPH, 0.7 * (spot.get("v") or self.fallback))
          self.store.comfort_speed(spot, max(floor, tg["vmin"] * 0.9))
          self.stats["harsh"] = self.stats.get("harsh", 0) + 1

  def save(self):
    """Never raises. After a failure the spots stay in memory and report() tries again later."""
    try:
      ok = self.store.save(self.wall())
    except Exception:
      ok = False
    self.saved_at = time.monotonic()
    self.save_errors = 0 if ok else self.save_errors + 1
    self.backup_due = True
    return ok

  # ---- called from handle()
  def trip(self, driving):
    if self.idle:
      return
    if driving and not self.driving:
      self.drop_upload()                   # nothing of a restore is left open across a drive: no upload, no undo
      self.forget_before()
      self.drive, self.started, self.trip_odo = self.drive_id(), False, self.odo
      self.stats = dict(bumps=0, potholes=0, warned=0, asked=0, slowed=0, refused=0)
      self.seen, self.inputs_ok = {}, True
      # nothing from the previous drive may leak into this one
      self.fixes.clear(); self.trail.clear(); self.bump_times.clear(); self.shakes.clear()
      self.jolts, self.announced, self.target, self.last_now = [], {}, None, 0.0
      self.searched, self.found, self.done = 0.0, (None, None), {}
      self.recent.clear()
      self.events = []
      self.bad_fix, self.heading, self.resume, self.promote, self.carry = -1e9, 0.0, None, None, None
      self.watch, self.judged, self.felt, self.fast = {}, set(), {}, False
      self.hole = dict(run=None, active=-1e9, last=None, last_v=0.0, seen=-1e9, quit=False)
      self.trouble, self.trip_at = {}, time.monotonic()
      self.spoke, self.new_bump, self.new_hole = -1e9, None, None
      if self.hook:
        self.hook.clear()
      self.frame, self.route, self.route_tries = None, None, 0
      self.yaw.update(raw=0.0, num=0.0, den=0.0, prev=None, last=None)
    if not driving and self.driving:
      with self.lock:
        self.save()
        if self.mapmode != "off":
          self.passed_out()
      self.export_due = True
      self.fixes.clear()
      self.trail.clear()
      self.target, self.road, self.card, self.events = None, "", "None ahead", []
    self.driving = driving

  # ---- exchange with the map package (parked only, called from report())
  def shared_ok(self):
    """The storage folder must be a real folder of this user that nobody else can enter."""
    try:
      st = os.lstat(self.shared)
      return stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid() and not st.st_mode & 0o077
    except (OSError, TypeError):
      return False

  def export(self):
    """The list the map shows: only what the review page lists too. Written whole, then moved into place."""
    self.export_due = False
    try:
      os.makedirs(self.shared, mode=0o700, exist_ok=True)   # ZeroG creates it only when its own save is used
    except OSError:
      pass
    if not self.shared_ok():
      return
    rows = [[s["id"], s["kind"], s["lat"], s["lon"], s["hdg"], s["n"], s["conf"], s["peak"],
             round(self.bump_speed(s) / KPH) if s["kind"] == core.BUMP else 0, int(s.get("t", 0))] for s in self.listed()]
    path = os.path.join(self.shared, EXPORT_NAME)
    try:
      fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
      with os.fdopen(fd, "w") as f:
        # own: bumps with a speed set by the user -> the speed learned underneath (0 = none yet); fresh: bumps
        # that have neither and use the default
        own = {str(s["id"]): round(min(max(s.get("v") or 0.0, 0.0), 40 * KPH) / KPH) for s in self.listed()
               if s["kind"] == core.BUMP and self.store.own_speed(s)}
        fresh = [s["id"] for s in self.listed() if s["kind"] == core.BUMP and not self.store.own_speed(s) and not s.get("v")]
        def pick(sums, mine=True):
          return dict({k: sums[k] for k in ("new", "known", "filled", "never", "full", "bad", "total")}, held=0 if mine else sums["strange"])
        up = self.upload
        json.dump({"version": 1, "time": int(self.wall()), "override": 0, "spots": rows,
                   "own": own, "fresh": fresh,
                   "copy": {"upload": None if up is None else dict(sha=up["sha"], same=up["same"], mine=pick(up["sums"]), other=pick(up["sums"], False)),
                            "earlier": pick(self.earlier) if self.earlier else None, "undo": self.can_undo(),
                            "note": self.copy_note[:100], "room": max(0, self.store.limit * 9 // 10 - len(self.store.spots))},
                   # the downloaded list: what this package makes of it, and the list's bumps passed lately
                   "mapped": {"mode": self.mapmode, "ok": bool(self.mapfile and self.mapfile.ok),
                              "why": self.mapfile.why if self.mapfile else "", "spots": self.mapfile.count if self.mapfile and self.mapfile.ok else 0,
                              "passed": [[k] + v for k, v in self.passed.items()]}},
                  f, separators=(",", ":"))
      os.replace(path + ".tmp", path)
    except (OSError, ValueError, TypeError):
      self.export_due = True               # tried again on a later call

  def passes_out(self):
    """Hands the new passes to the clips worker: merged into its file, spots that are gone dropped."""
    if not self.shared_ok():
      try:
        os.makedirs(self.shared, mode=0o700, exist_ok=True)
      except OSError:
        pass
      if not self.shared_ok():
        return
    path = os.path.join(self.shared, PASSES_NAME)
    known = {}
    try:
      fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
      with os.fdopen(fd) as f:
        st = os.fstat(f.fileno())
        if stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() and st.st_size <= 1 << 20:
          data = json.load(f)
          if isinstance(data, dict) and data.get("version") == 1 and isinstance(data.get("passes"), dict):
            known = data["passes"]
    except (OSError, ValueError, TypeError, RecursionError):
      known = {}
    alive = {str(s["id"]) for s in self.store.spots if s["conf"] != -1}
    rows = {}
    for key, row in list(known.items()) + [(str(k), v) for k, v in self.passes.items()]:
      if (key in alive and isinstance(row, list) and len(row) == 5 and isinstance(row[0], str) and ROUTE_FORM.match(row[0])
          and all(type(x) in (int, float) for x in row[1:])):
        rows[key] = row
    try:
      fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
      with os.fdopen(fd, "w") as f:
        json.dump({"version": 1, "passes": rows}, f, separators=(",", ":"))
      os.replace(path + ".tmp", path)
      self.passes, self.passes_due = {}, False
    except (OSError, ValueError, TypeError):
      pass                                 # tried again on a later call

  def clips_state(self):
    """One line for the card from the clips worker's own file. Read at most every 20 s."""
    if time.monotonic() - self.clip_read < 20.0:
      return
    self.clip_read, self.clip_text = time.monotonic(), "Nothing yet. Clips are cut while parked."
    try:
      fd = os.open(os.path.join(self.shared, CLIPS_NAME), os.O_RDONLY | os.O_NOFOLLOW)
      with os.fdopen(fd) as f:
        st = os.fstat(f.fileno())
        if not (stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() and st.st_size <= 1 << 20):
          return
        data = json.load(f)
      clips = data["clips"]
      size = sum(int(c[0]) for c in clips.values())
      note = data.get("note", "")
      self.clip_text = ("%d clips, %.1f MB" % (len(clips), size / 1e6)) + ((". " + str(note)[:70]) if note else "")
    except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, RecursionError):
      pass

  def requests_in(self):
    """Edit requests from the map: taken out of the way first, read with every field checked, then deleted.
    Anything unexpected is dropped; nothing in the file is used as a name or a path."""
    path = os.path.join(self.shared, REQUESTS_NAME)
    if not os.path.lexists(path) or not self.shared_ok():
      return
    taken = path + ".applying"
    rows = []
    try:
      os.replace(path, taken)
      fd = os.open(taken, os.O_RDONLY | os.O_NOFOLLOW)
      with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() and st.st_size <= 16384:
          data = json.loads(f.read(16385))
          if type(data) is dict and data.get("version") == 1 and type(data.get("requests")) is list:
            rows = data["requests"][:50]
    except (OSError, ValueError):
      self.requests_bad += 1
    finally:
      for remove in (os.unlink, os.rmdir):   # whatever it was, it must not stay in the way of the next file
        try:
          remove(taken)
          break
        except OSError:
          pass
    by_id = {s["id"]: s for s in self.listed()}
    changed = False
    for r in rows:
      if type(r) is dict and r.get("action") in ("restore", "undo_restore", "take_over", "drop_upload", "ignore_mapped"):
        name = r["action"]
        ok = (self.restore(r.get("sha"), r.get("mine") is True) if name == "restore" else self.undo() if name == "undo_restore"
              else self.take_over() if name == "take_over" else self.ignore(r.get("id")) if name == "ignore_mapped"
              else (self.drop_upload() or True))
        self.requests_done += ok
        self.requests_bad += not ok
        by_id = {s["id"]: s for s in self.listed()}
        continue
      if type(r) is not dict or type(r.get("id")) is not int or r.get("action") not in REQUEST_ACTIONS:
        self.requests_bad += 1
        continue
      s, name = by_id.get(r["id"]), r["action"]
      if s is None:
        self.requests_bad += 1
        continue
      if name == "speed":
        kph = r.get("kph")
        if type(kph) is not int or not (kph == 0 or 8 <= kph <= 40) or s["kind"] != core.BUMP:
          self.requests_bad += 1
          continue
        self.store.set_speed(s, kph)                   # 0 = back to the speed the package learns
      elif name == "confirm":
        s["conf"] = 1
      elif name == "delete":
        s["conf"] = -1                     # kept as a marker so it is not learned again
      else:
        s["kind"], s["conf"] = (core.BUMP if name == "as_bump" else core.POTHOLE), 1
      changed = True
      self.requests_done += 1
    if changed:
      self.store.dirty = True
      self.save()
    self.export_due = True

  # ---- speed bumps from a downloaded list
  def map_open(self):
    """Open the list when it is new or changed (looked at every 20 s; a download replaces the file whole)."""
    if time.monotonic() - self.mapchecked < 20.0:
      return
    self.mapchecked = time.monotonic()
    try:
      st = os.lstat(os.path.join(self.shared, MAPPED_NAME))
      stamp = (st.st_mtime_ns, st.st_size) if stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() else None
    except (OSError, TypeError):
      stamp = None
    if stamp != self.mapstamp:
      self.mapstamp, self.maptiles, self.mapstore = stamp, {}, None
      self.mapfile = mapped.MapFile(os.path.join(self.shared, MAPPED_NAME)) if stamp else None
      self.export_due = True

  def map_tiles(self, lat, lon):
    """Keep the tile of the car and its eight neighbours loaded (about 3 x 2 km); nothing else of the list is in
    memory. A tile that stays loaded keeps its spot records, so a bump being approached stays the same object."""
    f = self.mapfile
    if f is None or not f.ok:
      return
    col, row = int(math.floor((lon + 180.0) / mapped.TILE + 1e-9)), int(math.floor((lat + 90.0) / mapped.TILE + 1e-9))
    want = [((col + i) << 16) | (row + j) for i in (-1, 0, 1) for j in (-1, 0, 1) if 0 <= col + i < 36000 and 0 <= row + j < 18000]
    if self.mapstore is not None and set(want) == set(self.maptiles):
      return
    self.maptiles = {k: self.maptiles[k] if k in self.maptiles else f.tile(k) for k in want}
    store = core.SpotStore(None)
    store.spots = [s for k in want for s in self.maptiles[k]]
    store._index()
    self.mapstore = store                  # one assignment: the sensor thread sees the old or the new one

  def passed_in(self):
    raw, _ = self.read_file(PASSED_NAME, 16384) if self.shared else (None, None)
    try:
      rows = json.loads(raw)["passed"] if raw else []
      for r in rows[-PASSED_KEEP:]:
        if (type(r) is list and len(r) == 5 and type(r[0]) is int and r[0] >= mapped.FIRST_ID and all(type(x) in (int, float) and x == x for x in r[1:])
            and -90 <= r[1] <= 90 and -180 <= r[2] <= 180 and 0 <= r[3] < 360):
          self.passed[r[0]] = [r[1], r[2], r[3], int(r[4])]
    except (ValueError, KeyError, TypeError, RecursionError):
      pass

  def passed_out(self):
    if self.shared_ok():
      core.write_json(os.path.join(self.shared, PASSED_NAME), {"version": 1, "passed": [[k] + v for k, v in self.passed.items()]}, 0o600)

  def ignore(self, number):
    """"Wrong, ignore this one" for a bump of the list that was passed lately: a removed mark of the user's at its
    place in the learned list. It outlasts every new download, and it is in the backup like every removed mark."""
    row = self.passed.pop(number, None) if type(number) is int else None
    if row is None:
      return False
    lat, lon, hdg = row[:3]
    for t in self.store.near(lat, lon):
      if (t["kind"] == core.BUMP and core.bdiff(t["hdg"], hdg) <= self.store.HEADING
          and math.hypot(*core.offset_m(t["lat"], t["lon"], lat, lon)) <= self.store.RADIUS):
        t["conf"] = -1
        break
    else:
      s = dict(id=self.store.next_id, kind=core.BUMP, lat=round(lat, 6), lon=round(lon, 6), hdg=round(hdg) % 360, n=0, conf=-1,
               peak=0.0, v=0.0, obs=[[round(lat, 6), round(lon, 6), round(hdg) % 360]], drive="", t=int(self.wall()))
      self.store.next_id += 1
      self.store.spots.append(s)
      self.store._index()
    self.store.dirty = True
    self.save()
    self.passed_out()
    return True

  # ---- copies of the list (parked only, called from report())
  def read_file(self, name, limit=core.COPY_MAX_BYTES):
    """A regular file of this user in the storage folder, at most `limit` bytes: (bytes, stamp) or (None, None)."""
    try:
      fd = os.open(os.path.join(self.shared, name), os.O_RDONLY | os.O_NOFOLLOW)
      with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_size > limit:
          return None, None
        return f.read(limit + 1), (st.st_mtime_ns, st.st_size)
    except OSError:
      return None, None

  @staticmethod
  def parse_copy(raw):
    try:
      return core.read_copy(json.loads(raw)) if raw is not None and len(raw) <= core.COPY_MAX_BYTES else None
    except (ValueError, RecursionError, MemoryError):
      return None

  def remove(self, name):
    try:
      os.unlink(os.path.join(self.shared, name))
    except (OSError, TypeError):
      pass

  def drop_upload(self):
    if self.upload is not None or (self.shared and os.path.lexists(os.path.join(self.shared, RESTORE_NAME))):
      self.upload = None
      self.remove(RESTORE_NAME)
      self.export_due = True

  def forget_before(self):
    if self.before and os.path.lexists(self.before):
      try:
        os.unlink(self.before)
      except OSError:
        pass
      self.export_due = True

  def can_undo(self):
    return bool(self.before) and os.path.isfile(self.before) and not os.path.islink(self.before)

  def copies(self):
    """Keeps this list's copy under the fixed name current, notices a copy from an earlier install and an
    uploaded one. A copy that is not this list's is never overwritten: it is moved aside and offered."""
    if not self.shared_ok():
      return
    name = self.store.name()
    if self.backup_due or time.monotonic() - self.copy_checked > 20.0:
      self.copy_checked = time.monotonic()
      raw, _ = self.read_file(BACKUP_NAME)
      theirs = self.parse_copy(raw)
      path = os.path.join(self.shared, BACKUP_NAME)
      if theirs is not None and theirs["install"] != name and theirs["spots"]:
        try:
          if not os.path.lexists(os.path.join(self.shared, EARLIER_NAME)):
            os.replace(path, os.path.join(self.shared, EARLIER_NAME))
        except OSError:
          pass
        self.backup_due = True
      if self.backup_due:
        if self.store.dirty:
          self.save()                      # the name of the list is saved before a copy carries it
        if core.write_json(path, self.store.copy(self.wall()), 0o600):
          self.backup_due = False
      raw, _ = self.read_file(EARLIER_NAME)
      doc = self.parse_copy(raw)
      if raw is not None and (doc is None or doc["install"] == name):
        self.remove(EARLIER_NAME)          # not a copy, or this list's own: nothing to offer
        doc = None
      sums = self.store.take(doc, mine=True) if doc else None
      earlier = sums if sums and sums["new"] + sums["filled"] else None
      if earlier != self.earlier:
        self.earlier, self.export_due = earlier, True
    # an uploaded copy: read once per file, offered with its summary, dropped when it is too old
    raw_stamp = None
    try:
      st = os.lstat(os.path.join(self.shared, RESTORE_NAME))
      raw_stamp = (st.st_mtime_ns, st.st_size)
    except OSError:
      pass
    if raw_stamp is None:
      if self.upload is not None:
        self.upload, self.export_due = None, True
    elif self.upload is None or self.upload["stamp"] != raw_stamp:
      self.start(self.read_upload)
    elif time.monotonic() - self.upload["seen"] > RESTORE_KEEP_S:
      self.drop_upload()

  def start(self, work, *args):
    """Run `work` beside the calls ZeroG makes (it ends a worker whose call takes 2 s). One at a time; while it
    runs, report() leaves the list and the shared files alone."""
    if self.busy():
      return False
    def run():
      try:
        work(*args)
      except Exception:
        self.faults += 1
        self.copy_note = "The copy could not be handled"
      self.export_due = True
    self.job = threading.Thread(target=run, daemon=True)
    self.job.start()
    return True

  def busy(self):
    return self.job is not None and self.job.is_alive()

  def read_upload(self):
    raw, stamp = self.read_file(RESTORE_NAME)
    doc = self.parse_copy(raw)
    if doc is None:
      self.remove(RESTORE_NAME)
      self.upload, self.copy_note = None, "The uploaded file is not a Road Spots copy"
      return
    same = doc["install"] == self.store.name()
    self.upload = dict(stamp=stamp, seen=time.monotonic(), sha=hashlib.sha256(raw).hexdigest(), doc=doc, same=same,
                       sums=self.store.take(doc, mine=True))

  def job_done(self, seconds=30.0):
    """Wait for a running job (used by tests and nowhere in the package's own calls)."""
    if self.job is not None:
      self.job.join(seconds)

  def keep_before(self):
    """The list as it is now, for "Undo". Without it nothing is merged."""
    return bool(self.before) and core.write_json(self.before, self.store.document(self.store.spots), 0o600)

  def merge(self, doc, mine):
    if self.driving:
      return None
    if not self.keep_before():
      self.copy_note = "Nothing restored: the list from before could not be kept"
      return None
    with self.lock:                        # the sensor thread learns under this lock once a drive starts
      if self.driving:
        return None
      sums = self.store.take(doc, mine=mine, now=self.wall(), apply=True)
      self.save()
    self.copy_note = "Restored: %d new, %d completed, %d already known%s" % (
      sums["new"], sums["filled"], sums["known"], ", %d left out" % (sums["full"] + sums["bad"]) if sums["full"] + sums["bad"] else "")
    self.export_due = self.backup_due = True
    return sums

  def restore(self, sha, mine):
    """Apply the uploaded copy, and only the one whose summary was shown (same content)."""
    up = self.upload
    raw, _ = self.read_file(RESTORE_NAME)
    if up is None or raw is None or type(sha) is not str or hashlib.sha256(raw).hexdigest() != sha or up["sha"] != sha:
      return False
    def work():
      if self.merge(up["doc"], bool(mine) or up["same"]) is not None:
        self.drop_upload()
    return self.start(work)

  def take_over(self):
    def work():
      raw, _ = self.read_file(EARLIER_NAME)
      doc = self.parse_copy(raw)
      if doc is not None and self.merge(doc, True) is not None:
        self.remove(EARLIER_NAME)
        self.earlier = None
    return self.start(work)

  def undo(self):
    """Back to the list from before the last restore. Offered only until the next drive starts."""
    if not self.can_undo() or self.busy():
      return False
    old = core.SpotStore(self.before).load()
    if not old.spots and os.path.getsize(self.before) > 200:
      return False                         # the kept list cannot be read: leave everything as it is
    self.store.spots, self.store.next_id = old.spots, max(old.next_id, self.store.next_id)
    self.store._index()
    self.store.dirty = True
    if self.save():
      self.forget_before()
    self.review, self.copy_note = 0, "Restore undone"
    self.export_due = self.backup_due = True
    return True

  def listed(self):
    return sorted((s for s in self.store.spots if s["conf"] != -1 and (s["n"] >= 2 or s["conf"] == 1 or s["kind"] == core.BUMP)),
                  key=lambda s: s.get("t", 0), reverse=True)

  def action(self, name):
    if self.idle:
      return
    name = {"take_over_or_undo": "copy", "previous": "prev", "change_kind": "other_kind", "back_to_learned": "learned_speed"}.get(name, name)
    if name == "copy":                     # the "Known spots" card: take over an earlier install's spots, else undo
      if not self.driving and self.shared and self.shared_ok() and not self.busy():
        if self.earlier:
          self.take_over()
        elif self.can_undo():
          with self.lock:
            self.undo()
      return
    if name == "test_voice":
      kind = (VOICE_POTHOLE if self.voice else VOICE_AHEAD if self.bump_voice or self.mapmode != "off" else VOICE_SAVED if self.saved_voice
              else VOICE_HOLE_SAVED if self.hole_saved_voice else None)      # the first phrase that is switched on
      if kind is not None and not self.driving:
        self.seq += 1
        self.voice_left = 4
        self.voice_kind = kind
      return
    with self.lock:
      spots = self.listed()
      if not spots:
        return
      self.review %= len(spots)
      s = spots[self.review]
      if name == "next":
        self.review = (self.review + 1) % len(spots)
      elif name == "prev":
        self.review = (self.review - 1) % len(spots)
      elif name == "confirm":
        s["conf"] = 1
      elif name in ("as_bump", "as_pothole", "other_kind"):
        if name == "other_kind":           # one button for both since 0.4.0 (a package may show 16 cards)
          name = "as_pothole" if s["kind"] == core.BUMP else "as_bump"
        s["kind"], s["conf"] = (core.BUMP if name == "as_bump" else core.POTHOLE), 1
      elif name == "delete":
        s["conf"] = -1                     # kept as a marker so it is not learned again
      elif name in ("slower", "faster", "learned_speed"):
        if not (s["kind"] == core.BUMP or self.hole_slow) or (name == "learned_speed" and not self.store.own_speed(s)):
          return
        now = round(self.pass_speed(s) / KPH)
        self.store.set_speed(s, 0 if name == "learned_speed" else min(max(now + (SPEED_STEP if name == "faster" else -SPEED_STEP), 8), 40))
      else:
        return
      if name not in ("next", "prev"):
        self.store.dirty = True
        self.save()
        self.export_due = True

  def report(self):
    if self.idle:
      return dict(status=IDLE_TEXT, counts="", last="", road="", review="No spots yet", detail="", clips="")
    if self.mapmode != "off" and self.shared:
      # Outside the lock: reading a tile from storage must not hold up the thread that watches the road. That
      # thread only ever takes self.mapstore as a whole.
      try:
        self.map_open()
        fix = self.fixes[-1] if self.driving and self.fixes else None
        if fix is not None:
          self.map_tiles(fix[1], fix[2])
      except Exception:
        self.faults += 1                   # the downloaded list must never disturb the rest
    with self.lock:
      if self.store.dirty and time.monotonic() - self.saved_at > (30 if not self.driving else 300):
        self.save()
      if not self.driving and self.shared and not self.busy():
        try:
          self.requests_in()
          if not self.busy():
            self.copies()
          if self.export_due:
            self.export()
          if self.clips:
            if self.passes_due:
              self.passes_out()
            self.clips_state()
        except Exception:
          self.faults += 1                 # the exchange with the map must never disturb this package
          self.export_due = False
      spots = self.listed()
      bumps = sum(s["kind"] == core.BUMP for s in spots)
      more = ""
      if not self.driving:
        if self.busy():
          more = ". Working on a copy"
        elif self.earlier:
          more = ". Press to take over %d from an earlier install" % (self.earlier["new"] + self.earlier["filled"])
        elif self.can_undo():
          more = ". Press to undo the last restore"
      out = dict(status=self.status if not self.error else "Stopped (%s)" % self.error,
                 counts="%d speed bumps, %d potholes%s" % (bumps, len(spots) - bumps, more),
                 last="%d bumps, %d potholes felt; %d warnings, %d slowed (%d asked), %d refused%s" % (
                   self.stats["bumps"], self.stats["potholes"], self.stats["warned"], self.stats["slowed"], self.stats["asked"], self.stats["refused"],
                   "; %d from OpenStreetMap" % self.stats["mapped"] if self.stats.get("mapped") else ""),
                 road=self.card, review="No spots yet", detail="", clips=self.clip_text)
      if self.layout_ok is False:
        out["status"] = "Sensor layout not supported: bumps are not detected"
      elif self.note and not self.error:
        out["status"] = self.note
      elif self.save_errors and not self.error:
        out["status"] = "Running; saving failed (%d tries), spots are kept in memory" % self.save_errors
      elif self.learn_errors and not self.error:
        out["status"] = "Running; learning failed %d times" % self.learn_errors
      elif self.step_errors and not self.error:
        out["status"] = "Running; %d sensor errors (%s)" % (self.step_errors, self.step_error)
      elif self.faults and not self.error:
        out["status"] = "Running; %d internal errors" % self.faults
      if self.earlier and not self.driving and not self.error and out["status"] in ("Running", "Starting"):
        out["status"] = "Spots from an earlier install found: press 'Known spots' to take them over"
      if self.trouble and not self.error and self.layout_ok is not False:
        # what the hooks said about themselves comes first, and whatever else is wrong stays behind it
        rest = out["status"].replace("Running; ", "")
        out["status"] = "; ".join([self.trouble[k] for k in sorted(self.trouble)] + ([] if rest in ("Running", "Starting") else [rest]))
      if spots:
        self.review %= len(spots)
        s = spots[self.review]
        kind = "Speed bump" if s["kind"] == core.BUMP else "Pothole"
        out["review"] = "%d of %d: %s, %s" % (self.review + 1, len(spots), kind, "confirmed" if s["conf"] == 1 else "learned")
        age = max(0.0, self.wall() - s["t"]) / 86400 if s.get("t") else None
        parts = ["%d drives" % (self.store.bump_drives(s) if s["kind"] == core.BUMP else s["n"]), "strength %.1f" % s["peak"]]
        if s["kind"] == core.BUMP:
          if self.slow and self.bump_wait(s):
            parts.insert(0, self.bump_wait(s))
          parts.append("passes at %s (%s)" % (self.speed_text(self.bump_speed(s)), self.speed_from(s)))
        elif self.hole_slow:
          parts.insert(0, "slows to %s%s" % (self.speed_text(self.pass_speed(s)), " (set by you)" if self.store.own_speed(s) else "")
                       if self.hole_ok(s) else "not slowed for")
        if age is not None:
          parts.append("seen %d d ago" % age)
        parts.append("heading %s" % "N NE E SE S SW W NW".split()[int((s["hdg"] + 22.5) // 45) % 8])
        out["detail"] = ", ".join(parts)[:120]
    return out


def _clean(out):
  """ZeroG ends the worker when a returned field is too long or not printable."""
  for key, value in out.items():
    if isinstance(value, str):
      out[key] = "".join(c if c.isprintable() else " " for c in value)[:120]
  return out


def handle(event, data, context):
  """Nothing may be raised from here: ZeroG ends the worker on the first exception and only starts it again
  after a reboot."""
  global RUNTIME
  try:
    if RUNTIME is None:
      RUNTIME = Runtime(context)
  except Exception as error:
    return {"status": "Stopped (%s at start)" % type(error).__name__}
  rt = RUNTIME
  try:
    if event in ("onroad", "offroad"):
      rt.requests.append(event == "onroad")
    elif event == "action":
      rt.action(str(data.get("id", "")))
    if not rt.thread.is_alive():
      rt.catch_up()                        # no sensor thread: apply it here, so the end of a drive is still saved
  except Exception:
    rt.faults += 1
  try:
    return _clean(rt.report())
  except Exception as error:
    rt.faults += 1
    return {"status": "Running; card failed (%s)" % type(error).__name__}
