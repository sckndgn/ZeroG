# Changes

The newest test version is on the `beta` branch. Nothing is released as finished yet.

## 0.4.1 (31 December 2026)
- Doesn't slow for a speed bump around a sharp corner until the car has taken the corner. In a road test, 0.3.0 slowed for such a bump although the car went straight on.
- Measures the distance to the second of two bumps correctly when one of them is around a corner.
- Known limit: a bump right after a sharp corner is no longer prepared for before the corner. The car starts slowing for it after the turn.
- Not tested on the road yet. Road Spots Map stays at 0.3.0.

## 0.4.0 (30 December 2026)
- You can set your own speed for a single bump, in Galaxy or on the map. It stays until you change it.
- One button now switches a spot between speed bump and pothole.
- Not tested on the road yet.

## 0.3.0 (30 December 2026)
- Keeps a known bump when the learned way to it has gaps. In a road test, 0.2.0 lost a bump because of this.
- Optional short road clips for the map page, off by default.
- One short road test (6 minutes, 2 km): it slowed well for 3 known bumps, including the one 0.2.0 had lost, and once for a bump around a corner that the car didn't take.

## 0.2.0 (30 December 2026)
- Works with the new optional Road Spots Map package: see and correct your spots on a map while parked.
- New "Pothole ahead" voice, made from public-domain recordings.
- No change to how the car slows.

## 0.1.5 (30 December 2026)
- Keeps slowing for a bump when GPS drops out, for up to 10 seconds or 150 m, and lets go if the car turns off the road.
- Tries again when a bump was found too late, as soon as there is room to brake.
- Slows for two bumps close together as one stretch.
- Poor GPS no longer replaces a good learned approach.

## 0.1.4 (30 December 2026)
- Safer start and end of each drive, and learning continues after single sensor errors.
- Uses GPS time, so a wrong device clock can't expire spots.
- Your own speed over 40 km/h is saved as 40 km/h.

## 0.1.3 (30 December 2026)
- Learns bumps crossed very slowly, and saves your speed from the first crossing.

## 0.1.2 (30 December 2026)
- Fixed a problem that stopped the service on its first drive.

## 0.1.1 (30 December 2026)
- Split into a slowdown version (needs Konik) and a voice-only version.
