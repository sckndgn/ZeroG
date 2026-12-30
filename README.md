# Road Spots

A small hobby add-on that helps a comma with StarPilot remember speed bumps and potholes. After you drive over a speed bump once, it tries to slow the car down for it next time. After it feels the same pothole on two drives, a voice says "Pothole ahead" before the next one.

> **Use it at your own risk.** This is an experiment by one StarPilot user, tested on one car. It can miss a bump, find it too late, or slow down where there is nothing. You are always the driver: watch the road and be ready to brake. There is no warranty.
>
> **Not released yet.** The package files will be added here after more road tests.

**[Read the manual](https://sckndgn.github.io/ZeroG/)**

[![Watch the Road Spots film](docs/videos/play.jpg)](https://sckndgn.github.io/ZeroG/#film)

*Click the picture to watch the film (3 and a half minutes). You can also [open the video file](docs/videos/road-spots.mp4).*

## Why

On a dark country road, you often see a speed bump too late to brake gently. The small driving models that run on a comma have a hard time recognising bumps, potholes and rough road too. But the car can feel them, so Road Spots uses the accelerometer and GPS to remember where they are. It can't help with a bump you've never crossed before.

## What it does

- **Learns while you drive.** It saves the place, the direction and your speed.
- **Slows down for known speed bumps** while StarPilot controls the speed. It uses the speed you set for that bump, or your own last speed there. It can only lower the speed.
- **Warns about known potholes** by voice, about 4 seconds ahead. It doesn't brake for them.
- **Lets you correct it** in Galaxy while parked, or on an optional map on your home Wi-Fi.
- **Keeps your spots on the comma.** Road Spots has no network access.

## How much it has been tested

| | Amount | Result |
| --- | --- | --- |
| Offline, version 0.3.0 | 71 hours (3,847 km) of recorded drives | Slowdown active at 186 of 201 known bumps (93%), 3 needless slowdowns |
| On the car, versions 0.1.4 to 0.2.0 | About 50 minutes (19 km) with the slowdown on, all on one day | Many misses with 0.1.4. With 0.2.0, 10 of 11 crossings went well; at the other one the driver had to brake hard |
| On the car, versions 0.3.0 and 0.4.0 | Nothing yet | Still to be tested |

All of this is from one car, a Toyota Corolla Hybrid with a comma 4. Your results may be different.

## Two versions

| | Slowdown | Voice only |
| --- | --- | --- |
| Learns speed bumps and potholes | Yes | Yes |
| Voice warning before potholes | Yes | Yes |
| Slows down for speed bumps | Yes | No |
| Changes how the car drives | Yes | Never |
| Works with comma connect | No, needs Konik | Yes |

If you're unsure, start with voice only.

## Install, after the release

ZeroG is the add-on system inside StarPilot. While parked, open **Galaxy → ZeroG → Sources → GitHub**, enter `sckndgn/ZeroG` (or `sckndgn/ZeroG@voice` for voice only), install **Road Spots** and restart. You need a comma 4 and StarPilot with ZeroG extensions; we use 7.1.5 (testing).

## Thank you, eyezenheim2

The idea isn't ours. [eyezenheim2](https://github.com/eyezenheim2) taught a comma to feel potholes and speed bumps and to warn about them on the next drives, and shared the code. Watch [the video](https://youtu.be/wQfWNEgtgF8) and see [the original project](https://github.com/eyezenheim2/openpilot/tree/planted_steering2/openpilot/selfdrive/potholes).

Our pothole detection builds on that code. Road Spots adds its own way of recognising speed bumps, the slowdown, and the ZeroG package. The original project can also share spots between several commas, which Road Spots doesn't do. Details are in [THIRD_PARTY.md](THIRD_PARTY.md).

## Problems and ideas

Open an issue and tell us your car, StarPilot version, Road Spots version and what happened. **Don't post your spot file, drive logs or map screenshots**, because they show where you drive.

The code and this manual were written by Claude, Anthropic's AI, directed and tested by sckndgn.

The pothole voice is Piper's en_US-ljspeech-medium, trained on the public-domain LJ Speech recordings. The voice in the film is Kokoro (Apache 2.0).

See the [change list](CHANGELOG.md). Road Spots is an independent package, not made or endorsed by comma.ai or the StarPilot team.

## Licence

Road Spots is under the [MIT licence](LICENSE). The ZeroG tools in this repository (`catalog.py`, `zerog.py`, `studio.py`, `studio.html`, `HOWTO.md`, `ZEROG_AGENT.md` and `tests`) are by [firestar5683](https://github.com/firestar5683/ZeroG) and are not covered by it.
