"""Speed bumps from a downloaded list (0.6.1): reading the country file. No network, no writing.

The file (format "v1"), little endian:
  header  8s magic "RSMAP\\x001\\n", H header length, then that many bytes of JSON (source, country, date, ...),
          I number of tiles, I number of spots
  table   per tile, sorted: I key (column * 65536 + row of a 0.01 degree grid, column = floor((lon + 180) * 100),
          row = floor((lat + 90) * 100)), I offset of its spots from the end of the table; one more entry
          (key 0xFFFFFFFF) gives the end
  tile    per spot: H H position inside the tile (1/65536 of the tile each way: lon, lat), B heading (360/256
          degrees), B kind (bit 7: a bigger road runs beside its approach), B number of approaches; per approach: B number of points, per point, from the spot
          outwards: b b step east and north from the point before (0.5 m units), B heading there. Points lie
          50 m apart along the road, the first one 50 m before the spot.
A spot becomes the same kind of record the learned list holds, so the same matching code reads both.
The file comes from outside: every length is checked before it is used, and a tile that does not add up is
left out."""
import json
import os
import math
import struct

MAGIC = b"RSMAP\x001\n"
TILE = 0.01
STEP_M = 50.0
MAX_BYTES = 40 << 20
MAX_TILE_SPOTS = 1024                     # with at most 2,000,000 tiles every spot number fits 32 bits
FIRST_ID = 1 << 31                       # numbers of mapped spots start here; learned spots count up from 1
KINDS = ("bump", "hump", "table", "cushion", "other")
EARTH = 111320.0


def tile_key(lat, lon):
  return (int(math.floor((lon + 180.0) / TILE + 1e-9)) << 16) | int(math.floor((lat + 90.0) / TILE + 1e-9))


def _open(path):
  return os.fdopen(os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)), "rb")      # never through a link


class MapFile:
  """An opened country file: the table in memory, tiles read on demand. ok is False when the file is not usable;
  why says it in a few words."""

  def __init__(self, path):
    self.path, self.ok, self.why, self.info, self.keys, self.bad_tiles = path, False, "", {}, [], 0
    self.offsets, self.base, self.count = [], 0, 0
    try:
      with _open(path) as f:
        head = f.read(len(MAGIC) + 2)
        if len(head) != len(MAGIC) + 2 or head[:len(MAGIC)] != MAGIC:
          raise ValueError("not a speed bump list")
        size = struct.unpack("<H", head[len(MAGIC):])[0]
        raw = f.read(size + 8)
        if len(raw) != size + 8 or size > 4096:
          raise ValueError("header cut off")
        info = json.loads(raw[:size].decode("utf-8"))
        tiles, spots = struct.unpack("<II", raw[size:])
        f.seek(0, 2)
        total = f.tell()
        if type(info) is not dict or tiles > 2000000 or total > MAX_BYTES:
          raise ValueError("header out of range")
        f.seek(len(head) + size + 8)
        table = f.read((tiles + 1) * 8)
        if len(table) != (tiles + 1) * 8:
          raise ValueError("table cut off")
        flat = struct.unpack("<%dI" % (2 * (tiles + 1)), table)
        keys, offsets = list(flat[0::2]), list(flat[1::2])
        base = len(head) + size + 8 + len(table)
        if (keys[-1] != 0xFFFFFFFF or any(a >= b for a, b in zip(keys, keys[1:])) or offsets[0] != 0
            or any(a > b for a, b in zip(offsets, offsets[1:])) or base + offsets[-1] != total):
          raise ValueError("table does not add up")
      self.info = {k: (v if type(v) in (int, float) else str(v)[:80]) for k, v in info.items()
                   if type(k) is str and len(k) <= 24 and type(v) in (str, int, float)}
      self.keys, self.offsets, self.base, self.count, self.ok = keys, offsets, base, spots, True
    except (OSError, ValueError, struct.error, UnicodeDecodeError, RecursionError, MemoryError) as error:
      self.why = str(error)[:60] if isinstance(error, ValueError) else type(error).__name__

  def index(self, key):
    lo, hi = 0, len(self.keys) - 1
    while lo < hi:
      mid = (lo + hi) // 2
      if self.keys[mid] < key:
        lo = mid + 1
      else:
        hi = mid
    return lo if lo < len(self.keys) - 1 and self.keys[lo] == key else None

  def tile(self, key):
    """The spots of one tile as records like learned ones; [] for a tile without spots or one that does not add up."""
    i = self.index(key) if self.ok else None
    if i is None:
      return []
    try:
      with _open(self.path) as f:
        f.seek(self.base + self.offsets[i])
        raw = f.read(self.offsets[i + 1] - self.offsets[i])
      return decode_tile(raw, key, FIRST_ID + i * MAX_TILE_SPOTS, self.info.get("source", ""))
    except (OSError, ValueError, struct.error, IndexError):
      self.bad_tiles += 1
      return []


def decode_tile(raw, key, first_id, source=""):
  lon0, lat0 = (key >> 16) * TILE - 180.0, (key & 0xFFFF) * TILE - 90.0
  out, at, number = [], 0, 0
  while at < len(raw):
    x, y, hdg, kind, ways = struct.unpack_from("<HHBBB", raw, at)
    at += 7
    lat, lon = lat0 + (y + 0.5) / 65536.0 * TILE, lon0 + (x + 0.5) / 65536.0 * TILE
    north, east = 1.0 / EARTH, 1.0 / (EARTH * max(0.05, math.cos(math.radians(lat))))
    if ways > 3 or not -90.0 <= lat <= 90.0 or not -180.0 <= lon <= 180.0 or number >= MAX_TILE_SPOTS:
      raise ValueError("spot out of range")
    paths = []
    for _ in range(ways):
      n = raw[at]
      at += 1
      if not 0 < n <= 5 or at + 3 * n > len(raw):
        raise ValueError("approach out of range")
      plat, plon, path = lat, lon, []
      for k in range(n):
        de, dn, h = struct.unpack_from("<bbB", raw, at)
        at += 3
        plat, plon = plat + dn * 0.5 * north, plon + de * 0.5 * east
        path.append([STEP_M * (k + 1), round(plat, 6), round(plon, 6), round(h * 360.0 / 256.0)])
      paths.append(path)
    s = dict(id=first_id + number, kind="b", lat=round(lat, 6), lon=round(lon, 6), hdg=round(hdg * 360.0 / 256.0) % 360, n=0, conf=0,
             peak=0.0, v=0.0, obs=[], drive="", t=0, mapped=source or "list", sort=KINDS[kind & 0x7F] if kind & 0x7F < len(KINDS) else "")
    if kind & 0x80:
      s["beside"] = True                     # a bigger road runs beside its approach: never slowed for before it was felt
    if paths:
      s["paths"] = paths
    number += 1
    if kind & 0x7F < len(KINDS):             # a kind this version does not know (a later file) is not a speed bump
      out.append(s)
  return out
