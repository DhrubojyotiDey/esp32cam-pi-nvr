# The cameras report to the Pi and take its orders

The Pi is in charge. Every camera reports to it every few seconds and gets its orders with the answer. So a camera whose address has changed is found at once, and an order reaches a camera that the Pi can't call right now.

**State 2027-01-02:** the Pi's part runs on the Pi since 18:25. Firmware that reports is built: `s3-2.7` and `motion-16`, and `maixlink-5` for the MaixDuino. None of them has run on a real board yet. Older firmware works as before: the Pi calls the camera.

## Restart connection
The button is on the card of every camera without a picture, in its enlarged view and under **Details**. It tries one thing after the other until there are pictures again, and the page shows each step:

| Step | What happens | At most |
|---|---|---|
| Looking for the camera | The Pi calls it at the addresses it knows, then searches the network | a few seconds |
| Waiting for the camera to report | Only if nobody answers. The order to connect again waits for it | 3 min |
| Opening its picture stream again | The recorder closes the stream and opens a new one | 15 s |
| The camera joins the Wi-Fi again | Only with firmware that reports | 45 s |
| The camera restarts | From `motion-15` and `s3-2.6` on | 90 s |

It ends with "connected again", or with what is left to do by hand. **A camera without power can't be reached by any button.**

## Changing the Wi-Fi box
See [wifi-networks.md](wifi-networks.md): one camera with **Use now**, all of them with **All use …**. A camera knows only networks that were saved on it; the password is typed once on the page.

## For developers
`POST /api/v2/checkin` on the web app (port 8092), `Content-Type: application/json`, every 10 s, every 3 s while there are no pictures:

```json
{"id": "esp32cam-643200", "fw": "motion-16", "up_s": 4211, "rssi": -76, "streams": 1, "why": "power", "did": 1798893300, "err": ""}
```
Answer:
```json
{"ok": true, "picture_age_s": 0.1, "do": {"n": 1798893456, "cmd": "use", "ssid": "..."}}
```
- `do` is there only when there is an order: `reconnect` (close the streams, join the Wi-Fi again, report), `restart`, `use` (a saved network), `auto` (choose by itself).
- `n` always grows. The camera carries out each `n` once and then sends it as `did`, with a reason in `err` if it couldn't. The Pi repeats an order until then, for at most 3 minutes.
- Any answer, also 404 from a Pi without this, counts as contact with the Pi.
- A report from an address the Pi doesn't know gets no orders. The Pi first asks there whether it is that camera.
- There is no password, like everywhere in this system: whoever is on the home Wi-Fi could ask for the same things on the page.

Code: `pi/checkin.py` (reports and orders), `pi/reach.py` (Restart connection), `pi/wifi_networks.py` (networks). Test: `python3 pi/test_checkin.py`.
