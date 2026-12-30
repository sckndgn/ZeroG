# Road Spots

**Your comma remembers speed bumps and potholes.** Road Spots is a ZeroG package for StarPilot on the comma 4. Drive over a speed bump once, and the car eases down for it next time. Hit the same pothole on two drives, and a voice says "Pothole ahead" before the next one.

> **In testing.** Version 0.2.0 has passed its computer tests but hasn't been tested on the road yet. The package files will be added here after its road tests. Road Spots can miss a bump, find it too late or remember one that isn't there. You are the driver: always be ready to brake.

**[Read the full manual](https://sckndgn.github.io/ZeroG/)**

## What it does

- **Learns by driving.** The motion sensors feel bumps and potholes, and GPS adds the place and direction.
- **Slows for speed bumps** while StarPilot controls the speed. It uses the speed you chose the last time you crossed that bump yourself, and it can only lower the speed.
- **Warns about potholes** by voice, about 4 seconds ahead. It doesn't brake for them.
- **Lets you correct it.** Confirm, change or delete each spot in Galaxy while parked.
- **Keeps everything on the comma.** Road Spots has no network access.
- **Shows a map, if you want one.** The optional Road Spots Map package shows your spots in your phone's browser on home Wi-Fi while parked.

## Two versions

| | Full | Voice-only |
| --- | --- | --- |
| Pothole voice | Yes | Yes |
| Learns speed bumps | Yes | Yes |
| Slows down for speed bumps | Yes | No |
| Works on comma connect | No, needs Konik | Yes |

## What you need

- A comma 4, the only device the sensor layout was checked on
- StarPilot with ZeroG extensions, tested with 7.1.5 (testing)
- For the slowdown: a car where StarPilot controls the speed

## Install

Once the package is released: park, open **Galaxy → ZeroG → Sources → GitHub**, enter `sckndgn/ZeroG` (or `sckndgn/ZeroG@voice` for voice-only), install **Road Spots** and restart while parked.

## Thanks to eyezenheim2

Road Spots started with an idea from [eyezenheim2](https://github.com/eyezenheim2), who taught a comma to feel potholes and speed bumps and warn about them on the next drives. Watch [the video](https://youtu.be/wQfWNEgtgF8) and see [the original project](https://github.com/eyezenheim2/openpilot/tree/planted_steering2/openpilot/selfdrive/potholes).

Our pothole detection follows that method. Road Spots adds its own way of recognising speed bumps, slows the car down for them, and comes as a ZeroG package. The original project can also share spots between several commas, which Road Spots doesn't do. Details are in [THIRD_PARTY.md](THIRD_PARTY.md).

## Problems and ideas

Open an issue and tell us your car, StarPilot version, Road Spots version and what happened. **Don't post your spot file, drive logs or map screenshots**, because they show where you drive.

The code and this manual were written by Claude, Anthropic's AI, directed and tested by sckndgn.

The voice is Piper's en_US-ljspeech-medium, trained on the public-domain LJ Speech recordings.

See the [change list](CHANGELOG.md). Road Spots is an independent package, not made or endorsed by comma.ai or the StarPilot team.

## Licence

Road Spots is under the [MIT licence](LICENSE). The ZeroG tools in this repository (`catalog.py`, `zerog.py`, `studio.py`, `studio.html`, `HOWTO.md`, `ZEROG_AGENT.md` and `tests`) are by [firestar5683](https://github.com/firestar5683/ZeroG) and are not covered by it.
