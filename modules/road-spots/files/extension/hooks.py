"""Road Spots hooks. Two in soundd (voice), one in the planner (slowdown before speed bumps and potholes).
Rule for all three: the stock call always runs once and its result is returned unless a bump is really limiting
speed. No file or network access per call; the only I/O is one small WAV read when soundd starts."""
import math
import struct
import sys
import time

KEY = 87                                  # our sound slot: positive and not an AudibleAlert value
KEY_SAVED = 88                            # the second phrase ("Speed bump saved") has a slot of its own
KEY_AHEAD = 89                            # ... and so has the third ("Speed bump ahead")
KEY_HOLE_SAVED = 86                       # ... and the fourth ("Pothole saved", 0.6.1)
POTHOLE, SAVED, AHEAD, HOLE_SAVED = 1, 2, 3, 4   # the kind of voice a packet asks for
VOICE_CHANNEL, SLOW_CHANNEL = "roadSpotsVoice", "roadSpotsSlow"
PLAN_CHANNEL, SOUND_CHANNEL = "roadSpotsPlan", "roadSpotsSound"   # the hooks' own state, back to the service
STATE = struct.Struct("<QB")              # monotonic ns, state bits (bit 1 is always set)
PLAN_DEAD, PLAN_LIMITING = 2, 4
SOUND_OK, SOUND_POTHOLE, SOUND_SAVED, SOUND_AHEAD, SOUND_HOLE_SAVED = 2, 4, 8, 16, 32
FLOOR_NAME = "road-spots/pothole.wav"     # our entry in the loader's list of built-in sounds; not a stock file name
# kind -> slot, file, name in the loader's list. One volume setting for all (potholeVolume, "Warning volume").
PHRASES = {POTHOLE: (KEY, "pothole.wav", FLOOR_NAME),
           SAVED: (KEY_SAVED, "bump_saved.wav", "road-spots/bump_saved.wav"),
           AHEAD: (KEY_AHEAD, "bump_ahead.wav", "road-spots/bump_ahead.wav"),
           HOLE_SAVED: (KEY_HOLE_SAVED, "pothole_saved.wav", "road-spots/pothole_saved.wav")}
VOLUME = "potholeVolume"
VOICE = struct.Struct("<QIB")             # monotonic ns, sequence number, kind (until 0.4.1: "<QI"; another size is ignored)
SLOW = struct.Struct("<QIfff")            # monotonic ns, spot id, distance m, bump speed m/s, braking m/s2
VOICE_MAX_AGE_NS = 400_000_000
SLOW_MAX_AGE_NS = 1_200_000_000        # the hook dead-reckons in between, so a short stall of the worker is fine

_sound = {"ok": False, "tried": False, "phrases": {}, "sock": None, "seq": None}
_slow = {"sock": None, "planner": None, "packet": None, "dead": False}
_told = {}                                # channel -> [sender or False, time of the last packet, bits sent]


LISTED_FROM = 1 << 31                     # spot numbers of downloaded lists start here (mapped.FIRST_ID)
MAPPED_ON = ("voice only", "slow down after i've felt it once")
_ME = object()


def _only():
  """The same package installed from two sources puts two copies of these hooks into one process. Only the first
  one to be called works; the other passes everything through, so no warning is played or sent twice."""
  return sys.__dict__.setdefault("_road_spots_hooks", _ME) is _ME


def _tell(channel, bits):
  """Say on `channel` how this hook is doing: once a second, and at once when it changes. The service shows it
  on its cards. Never raises and never waits; after one failure this process stays silent, which the service
  reports as "not running"."""
  try:
    state = _told.get(channel)
    if state is None:
      from openpilot.cereal import messaging
      state = _told[channel] = [messaging.pub_sock(channel), 0.0, None]
    now = time.monotonic()
    if state[0] is False or (bits == state[2] and now - state[1] < 1.0):
      return
    state[1], state[2] = now, bits
    state[0].send(STATE.pack(time.monotonic_ns(), 1 | bits))
  except Exception:
    _told[channel] = [False, 0.0, None]


def _wanted(settings):
  """Which phrases the settings ask for, in the order they get a slot: the warnings first, the information
  after them, and "Speed bump ahead" last when only a downloaded list needs it (so it never takes a slot from a
  phrase that had one before). The menus name what they cover ("Potholes and speed bumps")."""
  def text(name, default):
    value = settings.get(name, default) if isinstance(settings, dict) else default
    return value.lower() if type(value) is str and len(value) <= 64 else default.lower()
  warn, saved, listed = text("voiceWarnings", "Potholes"), text("savedVoice", "Off"), text("mappedBumps", "Voice only")
  out = [POTHOLE] if "pothole" in warn else []
  if "bump" in warn:
    out.append(AHEAD)
  if "bump" in saved:
    out.append(SAVED)
  if "pothole" in saved:
    out.append(HOLE_SAVED)
  if AHEAD not in out and listed in MAPPED_ON:
    out.append(AHEAD)
  return out


def _gain(settings, name):
  """The volume setting as a factor: 0.1 to 1.0, and 1.0 for anything that is not such a number. The files are
  as loud as they can cleanly be; the setting only makes a phrase quieter, so nothing can clip here."""
  value = settings.get(name) if isinstance(settings, dict) else None
  if type(value) not in (int, float) or not 10 <= value <= 100:
    return 1.0
  return float(value) / 100.0


def _load_phrase(name, gain=1.0):
  import os
  import wave
  import numpy as np
  with wave.open(os.path.join(os.path.dirname(__file__), name), "rb") as w:
    if (w.getnchannels(), w.getsampwidth(), w.getframerate()) != (1, 2, 48000) or not 1 <= w.getnframes() <= 144000:
      raise ValueError("phrase must be mono 16-bit 48 kHz, at most 3 s")
    data = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.float32) / 32768.0
  if data.ndim != 1 or not 1 <= len(data) <= 144000 or not bool(np.isfinite(data).all()):
    raise ValueError("invalid phrase samples")
  if gain != 1.0:
    # The volume setting goes into the samples once, here. StarPilot's Prompt volume, Auto and mute apply on top.
    data = data * np.float32(gain)
  return np.ascontiguousarray(data, dtype=np.float32)


def _register(owner, settings):
  """Add our slots to soundd. Runs after every stock load_sounds call; cheap when nothing changed."""
  module = sys.modules[type(owner).__module__]
  phrases = _sound["phrases"]
  if not _sound["tried"]:
    _sound["tried"] = True
    if owner.__dict__.get("native_audio") is not None:
      return                              # too late: stay silent for good
    for kind in _wanted(settings):
      key, name, _ = PHRASES[kind]
      if key in module.sound_list or len(module.sound_list) >= 16:
        continue                          # no room: this phrase stays silent for good
      try:
        phrase = _load_phrase(name, _gain(settings, VOLUME))
      except Exception:
        continue                          # a missing or bad file silences its own phrase only
      # An existing file name keeps the stock loader's file list unchanged; the samples are swapped below.
      module.sound_list[key] = ("warning.wav", 1, module.MAX_VOLUME)
      module.ALERT_VOLUME_KEYS[key] = "PromptVolume"
      phrases[kind] = phrase
    _sound["ok"] = bool(phrases)
  if not _sound["ok"]:
    return
  # StarPilot keeps its own built-in sounds at half volume or more when the volume is on Auto. Give the phrases the
  # same minimum, or they are hard to hear in a quiet car. If the loader ever changes shape, play without the minimum.
  known = getattr(getattr(owner, "pack_loader", None), "builtin_sounds", None)
  for kind, phrase in phrases.items():
    key, _, floor = PHRASES[kind][:3]
    if owner.loaded_sounds.get(key) is not phrase:
      owner.loaded_sounds[key] = phrase              # always the same array object
    if type(known) is dict and known.get(floor) is not phrase:
      known[floor] = phrase


def sound_load(next_call, settings, *args, **kwargs):
  result = next_call(*args, **kwargs)
  if not _only():
    return result
  try:
    _register(args[0], settings)
  except Exception:
    _sound["ok"] = False                  # never trigger a slot if anything went wrong
  return result


def sound_alert(next_call, settings, *args, **kwargs):
  result = next_call(*args, **kwargs)
  if not _only():
    return result
  _tell(SOUND_CHANNEL, (SOUND_OK if _sound["ok"] else 0) | (SOUND_POTHOLE if POTHOLE in _sound["phrases"] else 0)
        | (SOUND_SAVED if SAVED in _sound["phrases"] else 0) | (SOUND_AHEAD if AHEAD in _sound["phrases"] else 0)
        | (SOUND_HOLE_SAVED if HOLE_SAVED in _sound["phrases"] else 0))
  if not _sound["ok"]:
    return result
  try:
    owner = args[0]
    if _sound["sock"] is None:
      from openpilot.cereal import messaging
      _sound["sock"] = messaging.sub_sock(VOICE_CHANNEL, conflate=True)
    packet = _sound["sock"].receive(non_blocking=True)
    if packet is not None and len(packet) == VOICE.size:
      stamp, seq, kind = VOICE.unpack(packet)
      if seq != _sound["seq"] and 0 <= time.monotonic_ns() - stamp <= VOICE_MAX_AGE_NS:
        _sound["seq"] = seq               # consumed even if an alert has priority: never play it late
        phrase = _sound["phrases"].get(kind)
        if phrase is not None:
          key = PHRASES[kind][0]
          none = sys.modules[type(owner).__module__].AudibleAlert.none
          # Over a StarPilot alert: never. The two warnings may also take over from "... saved",
          # which is only information; nothing takes over from a warning.
          free = owner.current_alert == none or (kind in (POTHOLE, AHEAD) and owner.current_alert in (KEY_SAVED, KEY_HOLE_SAVED))
          if free and owner.loaded_sounds.get(key) is phrase:
            owner.update_alert(key)
  except Exception:
    _sound["ok"] = False
  return result


def _bump_limit(sm, CP, cruise_mps):
  if _slow["planner"] is None:
    _slow["planner"] = "openpilot.selfdrive.controls.plannerd" in sys.modules
  if not _slow["planner"]:
    return None                           # status text and map processes call this function too: leave them alone
  cs, cc = sm["carState"], sm["carControl"]
  if (not CP.openpilotLongitudinalControl or getattr(CP, "passive", False) or getattr(CP, "dashcamOnly", False) or
      not cc.longActive or cs.gasPressed or cs.brakePressed or cs.standstill):
    return None
  v_ego = cs.vEgo
  if not (math.isfinite(cruise_mps) and cruise_mps > 0 and math.isfinite(v_ego) and v_ego >= 0):
    return None
  if _slow["sock"] is None:
    from openpilot.cereal import messaging
    _slow["sock"] = messaging.sub_sock(SLOW_CHANNEL, conflate=True)
  packet = _slow["sock"].receive(non_blocking=True)
  if packet is not None and len(packet) == SLOW.size:
    _slow["packet"] = SLOW.unpack(packet)
    if _slow["packet"][3] == 0.0 or _slow["packet"][1] >= LISTED_FROM:
      _slow["packet"] = None                # explicit cancel from the service: forget the bump at once. (And a second
                                            # lock: a spot of a downloaded list is never slowed for, whoever asks.)
  if _slow["packet"] is None:
    return None
  stamp, _spot, distance, v_bump, braking = _slow["packet"]
  age = time.monotonic_ns() - stamp
  if not 0 <= age <= SLOW_MAX_AGE_NS:
    return None                           # service silent or stopped: drive as stock
  if not (math.isfinite(distance) and 2.0 <= v_bump <= 15.0 and 0.2 <= braking <= 0.9):
    return None
  distance -= v_ego * age * 1e-9
  if distance < -15.0:
    return None                           # the service stops sending as soon as the sensors show the bump is behind
  limit = math.sqrt(v_bump * v_bump + 2.0 * braking * max(0.0, distance - 5.0))
  return limit if limit < cruise_mps else None      # not limiting: leave stock behaviour untouched


def bump_speed(next_call, settings, *args, **kwargs):
  stock = next_call(*args, **kwargs)
  if isinstance(settings, dict) and settings.get("bumpSlowdown", True) is not True and settings.get("potholeSlowdown", False) is not True:
    return stock                          # both slowdown switches are off: this hook does nothing at all
  if not _only():
    return stock
  if _slow["dead"]:
    _tell(PLAN_CHANNEL, PLAN_DEAD)
    return stock
  try:
    # cruise_ceiling(sm, CP, now_ns, cruise_mps, *, ...): today every caller passes these by position,
    # but accept them by name too, so a later change in call style does not switch the slowdown off unnoticed.
    given = list(args[:4]) + [kwargs[name] for name in ("sm", "CP", "now_ns", "cruise_mps")[len(args[:4]):]]
    limit = _bump_limit(given[0], given[1], given[3])
  except Exception:
    _slow["dead"] = True                  # one failure switches the slowdown off for this drive
    _tell(PLAN_CHANNEL, PLAN_DEAD)
    return stock
  if _slow["planner"]:                    # only the planner process reports: one sender per channel
    _tell(PLAN_CHANNEL, PLAN_LIMITING if limit is not None else 0)
  if limit is None:
    return stock
  return limit if stock is None else min(stock, limit)
