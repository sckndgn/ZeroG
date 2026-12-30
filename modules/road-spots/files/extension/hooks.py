"""Road Spots hooks. Two in soundd (voice), one in the planner (speed bump slowdown).
Rule for all three: the stock call always runs once and its result is returned unless a bump is really limiting
speed. No file or network access per call; the only I/O is one small WAV read when soundd starts."""
import math
import struct
import sys
import time

KEY = 87                                  # our sound slot: positive and not an AudibleAlert value
VOICE_CHANNEL, SLOW_CHANNEL = "roadSpotsVoice", "roadSpotsSlow"
FLOOR_NAME = "road-spots/pothole.wav"     # our entry in the loader's list of built-in sounds; not a stock file name
VOICE = struct.Struct("<QI")              # monotonic ns, sequence number
SLOW = struct.Struct("<QIfff")            # monotonic ns, spot id, distance m, bump speed m/s, braking m/s2
VOICE_MAX_AGE_NS = 400_000_000
SLOW_MAX_AGE_NS = 1_200_000_000        # the hook dead-reckons in between, so a short stall of the worker is fine

_sound = {"ok": False, "tried": False, "phrase": None, "sock": None, "seq": None}
_slow = {"sock": None, "planner": None, "packet": None, "dead": False}


def _load_phrase():
  import os
  import wave
  import numpy as np
  with wave.open(os.path.join(os.path.dirname(__file__), "pothole.wav"), "rb") as w:
    if (w.getnchannels(), w.getsampwidth(), w.getframerate()) != (1, 2, 48000) or not 1 <= w.getnframes() <= 144000:
      raise ValueError("phrase must be mono 16-bit 48 kHz, at most 3 s")
    data = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.float32) / 32768.0
  if data.ndim != 1 or not 1 <= len(data) <= 144000 or not bool(np.isfinite(data).all()):
    raise ValueError("invalid phrase samples")
  return np.ascontiguousarray(data)


def _register(owner):
  """Add our slot to soundd. Runs after every stock load_sounds call; cheap when nothing changed."""
  module = sys.modules[type(owner).__module__]
  if not _sound["tried"]:
    _sound["tried"] = True
    if owner.__dict__.get("native_audio") is not None or KEY in module.sound_list or len(module.sound_list) >= 16:
      return                              # too late or no room: stay silent for good
    _sound["phrase"] = _load_phrase()
    # An existing file name keeps the stock loader's file list unchanged; the samples are swapped below.
    module.sound_list[KEY] = ("warning.wav", 1, module.MAX_VOLUME)
    module.ALERT_VOLUME_KEYS[KEY] = "PromptVolume"
    _sound["ok"] = True
  if _sound["ok"] and owner.loaded_sounds.get(KEY) is not _sound["phrase"]:
    owner.loaded_sounds[KEY] = _sound["phrase"]      # always the same array object
  if _sound["ok"]:
    # StarPilot keeps its own built-in sounds at half volume or more when the volume is on Auto. Give the phrase the
    # same minimum, or it is hard to hear in a quiet car. If the loader ever changes shape, play without the minimum.
    known = getattr(getattr(owner, "pack_loader", None), "builtin_sounds", None)
    if type(known) is dict and known.get(FLOOR_NAME) is not _sound["phrase"]:
      known[FLOOR_NAME] = _sound["phrase"]


def sound_load(next_call, settings, *args, **kwargs):
  result = next_call(*args, **kwargs)
  try:
    _register(args[0])
  except Exception:
    _sound["ok"] = False                  # never trigger the slot if anything went wrong
  return result


def sound_alert(next_call, settings, *args, **kwargs):
  result = next_call(*args, **kwargs)
  if not _sound["ok"]:
    return result
  try:
    owner = args[0]
    if _sound["sock"] is None:
      from openpilot.cereal import messaging
      _sound["sock"] = messaging.sub_sock(VOICE_CHANNEL, conflate=True)
    packet = _sound["sock"].receive(non_blocking=True)
    if packet is not None and len(packet) == VOICE.size:
      stamp, seq = VOICE.unpack(packet)
      if seq != _sound["seq"] and 0 <= time.monotonic_ns() - stamp <= VOICE_MAX_AGE_NS:
        _sound["seq"] = seq               # consumed even if an alert has priority: never play it late
        none = sys.modules[type(owner).__module__].AudibleAlert.none
        if owner.current_alert == none and owner.loaded_sounds.get(KEY) is _sound["phrase"]:
          owner.update_alert(KEY)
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
    if _slow["packet"][3] == 0.0:
      _slow["packet"] = None                # explicit cancel from the service: forget the bump at once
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
  if _slow["dead"]:
    return stock
  try:
    # cruise_ceiling(sm, CP, now_ns, cruise_mps, *, ...): today every caller passes these by position,
    # but accept them by name too, so a later change in call style does not switch the slowdown off unnoticed.
    given = list(args[:4]) + [kwargs[name] for name in ("sm", "CP", "now_ns", "cruise_mps")[len(args[:4]):]]
    limit = _bump_limit(given[0], given[1], given[3])
  except Exception:
    _slow["dead"] = True                  # one failure switches the slowdown off for this drive
    return stock
  if limit is None:
    return stock
  return limit if stock is None else min(stock, limit)
