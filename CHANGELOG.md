# Changes

The newest test version is on the `beta` branch. Nothing is released as finished yet.

## 0.6.1 (1 January 2027)
- New: download the speed bumps of a country from OpenStreetMap on the map page, for now Türkiye or the Netherlands. Choose off, voice only, or slow down after the car has felt the bump once.
- New: save your list of spots as a file and restore it on the map page.
- New option: "Pothole saved" voice, when a pothole starts to count.
- After five slowdowns in a row without feeling a bump, the car stops slowing there until it feels it again.
- Shorter settings: one menu for the speed limit, one for the voice warnings, one for the "saved" voices and one volume.
- Shorter texts on the road card.
- Fixed: two known bumps could hide a pothole behind them when only the pothole slowdown was on.
- Fixed: the review buttons now appear in Galaxy.
- Removed: one speed for every bump, and the rule against learning near the start and end of a drive.
- After the update, check three settings, because they go back to their defaults: "Works below this speed", "Voice warnings" and "Voice when a new spot is saved". Your spots stay.
- Road Spots Map is now 0.5.0 and needs Road Spots 0.6.1. Update both together.

## 0.5.0 (1 January 2027)
- New limit: Road Spots slows and learns bumps only below a speed you choose, 70 km/h or 45 mph at first.
- New option: voice warning before speed bumps, off by default. It speaks early when the car can't slow in time.
- New option: slow down for potholes, off by default.
- A bump felt at high speed needs a second drive or your confirmation, and the car no longer slows for bumps you cross fast yourself.
- One unusually slow or fast crossing no longer changes a bump's speed.
- Repaired spots are forgotten after several smooth passes.
- The Galaxy card and the road card show when the slowdown or the voice has stopped working, and why the car isn't slowing.
- Stops a slowdown when the car's data stops coming.
- At most one pothole warning in 10 seconds.
- Parking near a spot no longer removes the speed you set for it, or your choice to never learn it again.
- Pothole hits no longer count as speed bump drives.
- "Slowed" on the Galaxy card now counts only when the car really slowed.
- Road Spots Map is now 0.3.1 and needs Road Spots 0.5.0. Update both together.

## 0.4.2 (1 January 2027)
- The "Pothole ahead" voice is louder.
- New optional voice: "Speed bump saved", when a speed bump is stored for the first time. It's off by default.
- Each voice has its own volume setting.
- Starts slowing earlier for a bump after a long bend, where 0.4.1 could start too late.
- Known limit: if a side road leaves at less than about 50° and the bump is close behind it, the car can also slow when you stay on the main road. Thanks to firestar4430 for finding this.
- Road Spots Map stays at 0.3.0.

## 0.4.1 (31 December 2026)
- Doesn't slow for a speed bump around a sharp corner until the car has taken the corner. In a road test, 0.3.0 slowed for such a bump although the car went straight on.
- Measures the distance to the second of two bumps correctly when one of them is around a corner.
- Known limit: a bump right after a sharp corner is no longer prepared for before the corner. The car starts slowing for it after the turn.
- Road Spots Map stays at 0.3.0.

## 0.4.0 (30 December 2026)
- You can set your own speed for a single bump, in Galaxy or on the map. It stays until you change it.
- One button now switches a spot between speed bump and pothole.

## 0.3.0 (30 December 2026)
- Keeps a known bump when the learned way to it has gaps. In a road test, 0.2.0 lost a bump because of this.
- Optional short road clips for the map page, off by default.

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
