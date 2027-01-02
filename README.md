# Road Spots

A small hobby add-on that helps a comma with StarPilot remember speed bumps and potholes. After you drive over a speed bump once, it tries to slow the car down for it next time. After it feels the same pothole on two drives, a voice says "Pothole ahead" before the next one.

> **Use it at your own risk.** This is an experiment by one StarPilot user, tested on one car. It can miss a bump, find it too late, or slow down where there is nothing. You are always the driver: watch the road and be ready to brake. There is no warranty.
>
> **Test version.** The package is on the `beta` branch, and road testing is still limited. See the [change list](CHANGELOG.md).

**[Read the manual](https://sckndgn.github.io/ZeroG/)**

https://github.com/user-attachments/assets/8e3beeeb-c394-4c6e-9b88-1b90dd2a758b

*The film takes 3 and a half minutes. There is also a [full-quality version to download](https://github.com/sckndgn/ZeroG/raw/main/docs/videos/road-spots.mp4) (28 MB). The film is older than this page, so use the install steps below.*

## Why

On a dark country road, you often see a speed bump too late to brake gently. The small driving models that run on a comma have a hard time recognising bumps, potholes and rough road too. But the car can feel them, so Road Spots uses the accelerometer and GPS to remember where they are. It can't help with a bump you've never crossed before.

## What it does

- **Learns while you drive.** It saves the place, the direction and your speed.
- **Slows down for known speed bumps** while StarPilot controls the speed. It uses the speed you set for that bump, or your own last speed there. It can only lower the speed, and it works only below a speed you choose (70 km/h or 43 mph at first).
- **Warns about known potholes** by voice, about 4 seconds ahead. If you turn it on, the car also slows down for them.
- **Can also speak before speed bumps** and when it saves a new spot. Both voices are off at first.
- **Can use speed bumps from OpenStreetMap.** You [download a country or state](https://sckndgn.github.io/ZeroG/#osm) on the map page. There are [lists](https://github.com/sckndgn/ZeroG/tree/data#readme) for the EU, the UK, Norway, Switzerland, Türkiye, the US and Canada. The car only announces these bumps. If you choose so, it also slows down once it has felt them itself.
- **Forgets repaired spots** after several smooth passes.
- **Lets you correct it** in Galaxy while parked, or on an optional [map](https://sckndgn.github.io/ZeroG/#map) on your home Wi-Fi. There you can also save and restore your list. The map is a separate package, because it needs network access.
- **Keeps your spots on the comma.** Road Spots has no network access.

## How much it has been tested

| | Amount | Result |
| --- | --- | --- |
| Offline | 71 hours (3,847 km) of recorded drives | The slowdown was active at about 9 of 10 known bumps, and rarely where it wasn't needed |
| On the car | Short drives so far | Early versions missed many bumps. Newer ones slowed well for most known bumps, but a miss or a needless slowdown can still happen |

All of this is from one car, a Toyota Corolla Hybrid with a comma 4. Your results may be different.

## Install the test version

**You need Konik instead of comma connect.** StarPilot allows add-ons that change driving only with Konik. Your comma becomes a new device there and has to be paired again. You also need a comma 4 and StarPilot with ZeroG, its add-on system; we use 7.1.5 (testing).

1. While parked, open **Galaxy → ZeroG → Sources**.
2. Choose **GitHub**, enter `sckndgn/ZeroG@beta` and tap **Find packages**.
3. Install **Road Spots**, and **Road Spots Map** if you want the map. If the comma still uses comma connect, Galaxy asks you to choose Konik first.
4. Restart the comma while parked. Road Spots should then say **Running**.

The [manual](https://sckndgn.github.io/ZeroG/#install) has the details, [every setting](https://sckndgn.github.io/ZeroG/#options) and what to do [when something isn't right](https://sckndgn.github.io/ZeroG/#problems).

## Known limits

- **Forks:** if a side road leaves at less than about 50° and the bump is close behind it, the car can slow down although you stay on the main road. Press the gas to keep your speed.
- **Sharp corners:** it waits until you have taken the corner, so it starts slowing late for a bump right after it. Please brake for the corner yourself.
- **Long bends:** it can start late for a bump right after a fast bend.
- **StarPilot updates:** an update can break Road Spots. After every update, check in Galaxy that it still says **Running**.

## Thank you, eyezenheim2

The idea isn't ours. [eyezenheim2](https://github.com/eyezenheim2) taught a comma to feel potholes and speed bumps and to warn about them on the next drives, and shared the code. Watch [the video](https://youtu.be/wQfWNEgtgF8) and see [the original project](https://github.com/eyezenheim2/openpilot/tree/planted_steering2/openpilot/selfdrive/potholes).

Our pothole detection builds on that code. Road Spots adds its own way of recognising speed bumps, the slowdown, and the ZeroG package. The original project can also share spots between several commas, which Road Spots doesn't do. Details are in [THIRD_PARTY.md](THIRD_PARTY.md).

## Problems and ideas

[Open an issue](https://github.com/sckndgn/ZeroG/issues) and tell us your car, StarPilot version, Road Spots version and what happened. You don't need to add drive logs or your spot list.

The code and this manual were written by Claude, Anthropic's AI, directed and tested by sckndgn.

The voices in the car are Piper's en_US-ljspeech-medium, trained on the public-domain LJ Speech recordings. The voice in the film is Kokoro (Apache 2.0).

See the [change list](CHANGELOG.md). Road Spots is an independent package, not made or endorsed by comma.ai or the StarPilot team.

## Licence

The speed bump lists are made from data © [OpenStreetMap contributors](https://www.openstreetmap.org/copyright), under the Open Database License (ODbL).

Road Spots is under the [MIT licence](LICENSE). The ZeroG tools in this repository (`catalog.py`, `zerog.py`, `studio.py`, `studio.html`, `HOWTO.md`, `ZEROG_AGENT.md` and `tests`) are by [firestar5683](https://github.com/firestar5683/ZeroG) and are not covered by it.
