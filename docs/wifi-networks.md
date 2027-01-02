# Wi-Fi networks of the cameras

A camera with `motion-13` (ESP32-CAM) or `s3-2.0` (ESP32-S3) or newer remembers up to **5 networks** and moves between them, by itself or when you say so. The page shows how strong each camera's signal is. The MaixDuino takes part from `maixlink-5` on; with older firmware its Wi-Fi is set over USB.

**Not yet tried on a real camera** (2026-12-27). What was tested, and how, is in [test-log.md](test-log.md).

## On the page
- Four bars on every camera card: strong (-55 dBm or better), good (-67), fair (-75), weak (below that). With older firmware the bars are there too.
- Camera > **Details** > **Wi-Fi**: the network in use, the saved networks, and adding one. "Look for networks" lists what the camera itself can see; the picture may pause for some seconds.
- **Also save it on** gives the same network to your other cameras in one go. They stay where they are.
- **Use now** changes the network, and the camera then stays on that one while it works. **Choose the network by itself** gives the choice back to the camera.
- **All cameras**: "All use …" sends every camera to one saved network, one after the other, and shows how far it is. It stops at the first camera that doesn't get there and leaves the rest where they are. A camera that doesn't have the network saved, or doesn't answer, is skipped and named. "Each chooses by itself" undoes it.

Every network must lead to the same home network as the Pi: a second router set up as an access point, or a mesh. A guest network usually keeps devices apart, and then the Pi can't reach the camera. The cameras use 2.4 GHz only.

## When a camera moves by itself
| Situation | What it does |
|---|---|
| Signal below -72 dBm for 30 s | Looks around. Moves if a saved network, or another access point with the same name, is at least 10 dB stronger. Looks again after 5 minutes, then ever more rarely, up to once an hour |
| The connection is lost | Tries the same network once more after 3 s, then looks around and tries all saved networks in reach, the best first. The waits between rounds grow: 5, 8, 13, then 20 s |
| Connected, but the Pi can't be reached | From `s3-2.7` and `motion-16`: joins again after 30 s, tries the other saved networks after 90 s, a minute each, and restarts after 5 minutes, see [firmware.md](firmware.md#check-in-and-orders). Before: tries the other saved networks after 3 minutes |
| A network that worked before refuses the password, or the Pi isn't reachable there | Gives it another chance after 30 minutes, then ever more rarely (the pause doubles, up to 16 hours). A network that never worked is not tried again until you choose it, or until nothing else is left |
| Nothing works | Restarts after 60 s with one saved network, plus 20 s for each saved network with more than one |

## The way back
A new network counts only when **the Pi has reached the camera there**, within 2 minutes. Otherwise the camera returns to the network it came from, and the page says why: password not accepted, network not found, no address, Pi not reachable. The last network that worked is also kept where older firmware looks for it, so going back to an older version keeps the camera connected.

If the camera gets another address on the new network, the web app and the recorder look for it and go on there. They share the result in `/var/lib/esp32cam-nvr/address/`, and search the network at most every 40 s for one camera, and ever more rarely (up to every 5 minutes) while it stays away.

## Passwords
- They are kept in the camera only. The Pi passes a password on and forgets it. No answer, page or log contains one, and the log leaves out the names of networks too.
- The page has no login and uses plain HTTP, like the rest of this system. Somebody who is already on your home Wi-Fi could therefore read a password while it is being sent, and could change a camera's network.
- An upload by USB erases all saved networks. Updates over Wi-Fi keep them.

## For developers
- Firmware: `firmware/common/wifi_networks.h`, copied into both firmwares by `tools/sync_wireless_update.sh`. The starter keeps its own small code for one network (`starter_wifi.inc`). Test without a board: the command is at the top of `firmware/test_wifi_networks/test.cpp`.
- Camera: `GET /wifi`, and `POST /wifi` with a form: `do=add&ssid=…&pass=…[&use=1]`, `do=use&ssid=…`, `do=auto`, `do=forget&ssid=…`, `do=scan`. Only the paired Pi may ask.
- Pi: `pi/wifi_networks.py`, `GET` and `POST /api/v2/cameras/<id>/wifi`. It asks a camera every 30 s while the page is open, every 10 s with the Wi-Fi window open, every 2 s during a move, and otherwise not at all. `{"do":"use","ssid":"…","all":true}` and `{"do":"auto","all":true}` are for all cameras. Tests: `python3 pi/test_wifi_networks.py` and `python3 pi/test_checkin.py`, with the pretend cameras of `pi/pretend_camera.py`.
