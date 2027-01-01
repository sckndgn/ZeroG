

# Road Spots

A small hobby add-on that helps a comma with StarPilot remember speed bumps and potholes. After you drive over a speed bump once, it tries to slow the car down for it next time. After it feels the same pothole on two drives, a voice says "Pothole ahead" before the next one.

> **Use it at your own risk.** This is an experiment by one StarPilot user, tested on one car. It can miss a bump, find it too late, or slow down where there is nothing. You are always the driver: watch the road and be ready to brake. There is no warranty.
>
> **Test version.** The package is on the `beta` branch, and road testing is still limited. See the [change list](CHANGELOG.md).

**[Read the manual](https://sckndgn.github.io/ZeroG/)**

https://github.com/user-attachments/assets/8e3beeeb-c394-4c6e-9b88-1b90dd2a758b

*The film takes 3 and a half minutes. There is also a [full-quality version to download](https://github.com/sckndgn/ZeroG/raw/main/docs/videos/road-spots.mp4) (28 MB).*

## Why

On a dark country road, you often see a speed bump too late to brake gently. The small driving models that run on a comma have a hard time recognising bumps, potholes and rough road too. But the car can feel them, so Road Spots uses the accelerometer and GPS to remember where they are. It can't help with a bump you've never crossed before.

## What it does

- **Learns while you drive.** It saves the place, the direction and your speed.
- **Slows down for known speed bumps** while StarPilot controls the speed. It uses the speed you set for that bump, or your own last speed there. It can only lower the speed.
- **Warns about known potholes** by voice, about 4 seconds ahead. It doesn't brake for them.
- **Tells you when it saves a new speed bump**, if you turn that voice on.
- **Lets you correct it** in Galaxy while parked, or on an optional map on your home Wi-Fi.
- **Keeps your spots on the comma.** Road Spots has no network access.

## How much it has been tested

| | Amount | Result |
| --- | --- | --- |
| Offline | 71 hours (3,847 km) of recorded drives | The slowdown was active at about 9 of 10 known bumps, and rarely where it wasn't needed |
| On the car | Short drives so far | Early versions missed many bumps. Newer ones slowed well for most known bumps, but a miss or a needless slowdown can still happen |

All of this is from one car, a Toyota Corolla Hybrid with a comma 4. Your results may be different.

## Settings

You find them in **Galaxy → ZeroG → Installed → Road Spots → Settings**. Restart the comma while parked to apply a change.

| Setting | Default | What it does |
| --- | --- | --- |
| Learn new spots while driving | On | Turn it off to keep only the spots you already have. |
| Keep 100 m around trip start and end private | On | Nothing is learned near the places where drives start or end. |
| Voice warning before potholes | On | Turns the “Pothole ahead” voice on or off. |
| Pothole voice volume | 100% | From 10 to 100%. |
| Voice when a new speed bump is saved | Off | Says “Speed bump saved” once, when a bump is stored for the first time. |
| Bump saved voice volume | 100% | From 10 to 100%. |
| Pothole warning time | 4 s | From 2 to 8 seconds ahead. |
| Pothole strength needed for a warning | 60 | From 30 to 80. Lower gives more warnings, including for small holes. |
| Pothole: drives before it counts | 2 | Raise it if you get warnings for things that aren't potholes. |
| Slow down for speed bumps (slowdown version) | On | The switch for everything that changes driving. |
| Speed bump: drives before it counts (slowdown version) | 1 | Raise it to 2 or 3 for more certainty before the car slows. |
| Speed bump detection sensitivity | Normal | High also finds gentle ramps. Low finds only clear bumps. |
| Speed over every bump (slowdown version) | 0 (learned) | Sets one speed for all bumps, up to 40 km/h. A speed you set for a single bump still wins. |
| Speed over a bump with no manual pass yet (slowdown version) | 20 km/h | Used until you've crossed the bump yourself. From 10 to 40 km/h. |
| Braking strength before a bump (slowdown version) | Gentle | Gentle starts earliest. Normal and firm start later and can still handle bumps found late. They brake at 0.4, 0.6 and 0.8 m/s². |
| Lower a bump's speed after a harsh pass (slowdown version) | Off | If the car shook too hard, it takes that bump 10% slower next time. Crossing it yourself resets this. |
| Show the next spot on the road screen | Off | A small card with the distance to the next spot. |
| Keep a short road clip of each spot | Off | While parked, saves a few seconds of road video per spot for the map page, 50 MB in all. Clips can show other cars and number plates. |

StarPilot's own **General Prompt** volume in Galaxy also applies to both voices. Set it high too if they're hard to hear.

With the optional **Road Spots Map** package, you can also see and correct your spots on a map on your home Wi-Fi, and set a speed for a single bump. It's a separate package because it needs network access, and StarPilot pauses such packages while the comma is offline. In one package, the slowdown would stop too.

To open the map:

1. In Galaxy, open **Road Spots Map**, turn on **Map page on the home network (parked only)** and restart the comma while parked. It's off by default.
2. Open **Road Spots Map** in Galaxy again. The address is shown there under **Open in your browser**, for example `http://192.168.1.50:8098`. It's your own comma's address, so yours will be different.
3. Open that address on the same Wi-Fi, in the same browser where Galaxy is open.

The map only works while parked, with the comma on Wi-Fi (or Ethernet) with internet. If there's no address, look at **State** on the same page.

## Known limits

- **Forks:** if a side road leaves at less than about 50° and the bump is close behind it, the car can slow down although you stay on the main road. Press the gas to keep your speed.
- **Sharp corners:** it waits until you have taken the corner, so it starts slowing late for a bump right after it. Please brake for the corner yourself.
- **Long bends:** it can start late for a bump right after a fast bend.

## Two versions

| | Slowdown | Voice only |
| --- | --- | --- |
| Learns speed bumps and potholes | Yes | Yes |
| Voice warning before potholes | Yes | Yes |
| Slows down for speed bumps | Yes | No |
| Changes how the car drives | Yes | Never |
| Works with comma connect | No, needs Konik | Yes |

The voice-only version isn't published yet.

## Install the test version

ZeroG is the add-on system inside StarPilot. While parked, open **Galaxy → ZeroG → Sources → GitHub**, enter `sckndgn/ZeroG@beta`, turn on **Show betas** under **Browse**, install **Road Spots** (and **Road Spots Map** if you want the map), then restart. You need a comma 4 and StarPilot with ZeroG extensions; we use 7.1.5 (testing).

## Thank you, eyezenheim2

The idea isn't ours. [eyezenheim2](https://github.com/eyezenheim2) taught a comma to feel potholes and speed bumps and to warn about them on the next drives, and shared the code. Watch [the video](https://youtu.be/wQfWNEgtgF8) and see [the original project](https://github.com/eyezenheim2/openpilot/tree/planted_steering2/openpilot/selfdrive/potholes).

Our pothole detection builds on that code. Road Spots adds its own way of recognising speed bumps, the slowdown, and the ZeroG package. The original project can also share spots between several commas, which Road Spots doesn't do. Details are in [THIRD_PARTY.md](THIRD_PARTY.md).

## Problems and ideas

Open an issue and tell us your car, StarPilot version, Road Spots version and what happened. **Don't post your spot file, drive logs or map screenshots**, because they show where you drive.

The code and this manual were written by Claude, Anthropic's AI, directed and tested by sckndgn.

The voices in the car are Piper's en_US-ljspeech-medium, trained on the public-domain LJ Speech recordings. The voice in the film is Kokoro (Apache 2.0).

See the [change list](CHANGELOG.md). Road Spots is an independent package, not made or endorsed by comma.ai or the StarPilot team.

## Licence

Road Spots is under the [MIT licence](LICENSE). The ZeroG tools in this repository (`catalog.py`, `zerog.py`, `studio.py`, `studio.html`, `HOWTO.md`, `ZEROG_AGENT.md` and `tests`) are by [firestar5683](https://github.com/firestar5683/ZeroG) and are not covered by it.
