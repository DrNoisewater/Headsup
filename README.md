# Headsup

Traffic alerts **before** you leave the house.

Every morning Headsup checks live traffic from home to each place you might drive to.
You get a quick summary on your phone, and a loud alert if a route is running slow,
with what's causing it, a faster way, and how much earlier to leave.

- Live traffic from **TomTom** (free tier, no credit card)
- Push alerts with **ntfy** (free app, Android + iPhone), email optional
- Learns what *your* normal drive looks like after a week or so
- Runs as one small Docker container. No dependencies beyond Python's standard library.

## What you get

```
⚠️ Mason: +12 min
52 min right now (normally 40).
Cause: a crash on I-275 (+12 min).
Fastest way now: via I-275 & I-71.
Other option: via OH-32, 65 min.
Leave about 12 min earlier than usual.
```

It follows up with **🔺 getting worse** if the delay grows by 5+ more minutes, and **✅ cleared up** when it's back to normal.
The morning summary (07:30 by default) lists every place, so it doesn't matter which store you're working at that day.

## Setup (about 15 minutes)

### 1. TomTom key
1. Sign up at <https://developer.tomtom.com> (free, no card).
2. Copy the API key from your dashboard.

The free tier is 2,500 requests a day. Headsup uses about 150 a day with 5 places.

### 2. ntfy on your phones
1. Install **ntfy** from the Play Store or App Store.
2. Tap **+** and subscribe to the `ntfy_topic` from your `[[people]]` block in `config.toml`.
   Each person subscribes to their own topic.
3. Topic names work like passwords on the public ntfy.sh server, so keep them long and random.
   You can also self-host ntfy and point `[ntfy] server` at it.

### 3. Run it on the server
```bash
git clone https://github.com/DrNoisewater/Headsup.git
cd Headsup
cp config.example.toml config.toml   # skip if you already have a config.toml
sudo chown 1000 config.toml          # lets the settings page save it
docker compose up -d --build
```
`config.toml` is git-ignored, so your addresses and keys never get committed.

### 4. Finish setup in the browser
Open `http://<server>:8095`, go to any settings tab and create a settings password.
Then fill in the TomTom key (Advanced), home and places (Places), and each person (People).
Every tab has test buttons: check an address lands in the right spot, send a test alert, check the key.
**Save changes** checks everything, keeps a backup of the old file, and Headsup uses the new settings straight away, with no restart.

Forgot the settings password? `docker exec headsup rm /data/admin.json`, then set a new one on the page.
In Portainer this shows up as the `headsup` container. The status page uses port **8095** on the server. If that's taken, change the left side of `"8095:8080"` in `docker-compose.yml`.

### 5. Check it works
```bash
docker exec headsup python -m headsup --test-notify   # both phones should buzz
docker exec headsup python -m headsup --check-now     # prints live times for every place
```
If an address lands in the wrong place, add `lat = …` and `lon = …` to that place in
`config.toml`. You can copy them by right-clicking the spot in Google Maps.

Status page: `http://<server>:8095` (it also works over Tailscale).

## Tuning (settings page, or config.toml)

| Setting | Default | Meaning |
|---|---|---|
| `watch_from` / `watch_until` | 07:00 / 09:30 | when to check, per person |
| `summary_at` | 07:30 | morning summary time |
| `summary` | always | `always`, `only_if_slow`, or `off` |
| `days` | all | per person, or per place (e.g. a store you only go to on Sundays) |
| `alert_minutes` | 8 | how much slower than normal counts as slow |
| `worse_minutes` | 5 | extra delay before a follow-up alert |
| `poll_minutes` | 5 | how often to check |

Changes made on the settings page apply straight away. If you edit `config.toml` by hand, restart the container: `docker restart headsup`.
The last 30 versions are kept and can be restored from Settings > Advanced.

## How "normal" works
For the first week Headsup compares against TomTom's typical traffic for that time of day.
After it has 5+ days of its own checks for a place, it switches to the median of **your**
drives at that time (±15 min, same weekday/weekend, last 6 weeks). The status page shows which one it's using.

## Development
```bash
python -m unittest discover -s tests -v   # simulated mornings, no network needed
```
