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
🔴 Mason +12 min · leave by 7:08 AM
52 min · usually 40 · 💥 Crash · ❄️ Snow
[ Directions ]  [ Snooze today ]  [ Details ]
```

Titles work like a traffic light: 🟢 normal, 🟡 a little slow, 🔴 leave early. The title says what to do,
and one line below has the drive time, then what's going on as an icon and one word: what's on the road
(💥 Crash, 🚧 Roadwork, ⛔ Closed, ⚠️ Hazard, 🚗 Stalled car, 🚑 Emergency, 🏟️ Event) and the weather during your drive
(🌁 Fog, 🌦️ Drizzle, 🌧️ Rain, ❄️ Snow, 🧊 Ice, ⛈️ Storms, 🌬️ Windy, 🌀 Hurricane winds). Fine weather is just an icon (☀️ 🌙 ⛅ ☁️).
Headsup isn't a map: tap an alert for directions in Google Maps, Apple Maps or Waze. **Snooze today** stops alerts until tomorrow.
It follows up with **🔺 now +N min** if the delay grows by 5+ more minutes, and **🟢 cleared up** when it's back to normal.
On Android the follow-up replaces the first alert instead of piling up (needs an up-to-date ntfy app), and the picture
beside each alert is coloured to match: green all clear, red leave early, orange wake up, night blue for the weather heads-up.
If snow, ice or storms are forecast for tomorrow's drive, you get a heads-up the evening before, with a
**Wake me 20 min early** button when your wake-up is on (Android and iPhone).
The Notifications tab on the settings page shows a live preview of every kind of alert and what each icon means.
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
3. Optional, but it looks nicer: in the topic's subscription settings, set the display name to **Headsup**,
   so alerts say Headsup instead of the topic name.
4. Topic names work like passwords on the public ntfy.sh server, so keep them long and random.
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
| `trips` | | per person: each place, the days you drive there, and the time you need to **arrive by**. Headsup learns your usual drive and watches the hour before you'd normally leave, then tells you when to leave. Trips can also be a fixed watch window, the drive home, or a one-off date. |
| `paused_until` | | per person: no alerts until after this date (vacation, sick day) |
| `wake`, `wake_at`, `ready` | off, 07:00, 25 | per person: wake up early when traffic means leaving sooner (needs an arrive-by trip) |
| `phone` | android | per person: `android` rings through Do Not Disturb via ntfy; `iphone` uses a Shortcut that sets a Clock alarm (steps on the settings page) |
| `maps` | auto | per person: which app Directions opens (`google`, `apple` or `waze`; auto picks by phone) |
| `public_url` | | this page's address as your phone reaches it (for example over Tailscale). Adds **Snooze today** and **Details** buttons to alerts |
| `holidays` | US | skip weekly trips on public holidays (`US`, `UK`, `CA` or `""`) |
| `days_off` | | extra household days off |
| `weather` | true | the weather during your drive: an icon when it's fine (☀️ ⛅ ☁️), an icon and one word when it could slow you down (🌁 Fog, 🌧️ Rain, ❄️ Snow, …). Those also make "only if slow" people get the summary. From open-meteo.com |
| `evening_heads_up`, `evening_at` | true, 20:00 | the night before a drive, a heads-up if snow, ice or storms are forecast for it, with a **Wake me 20 min early** button (needs wake-up on and `public_url`) |
| `summary_at` | 07:30 | morning summary time |
| `summary` | always | `always`, `only_if_slow`, or `off` |
| `alert_minutes` | 8 | how much slower than normal counts as slow |
| `worse_minutes` | 5 | extra delay before a follow-up alert |
| `poll_minutes` | 5 | how often to check |

Changes made on the settings page apply straight away. If you edit `config.toml` by hand, restart the container: `docker restart headsup`.
The last 30 versions are kept and can be restored from Settings > Advanced.

## The settings page
- **Status**: when to leave for each trip, today's drive times, weather, and a history chart per route (click a card).
- **People**: each person's trips on a week view, pause alerts, notification settings.
- **Places**, **Alerts** (thresholds, holidays, days off, weather), **Notifications**.
- **Message**: send your own notification, and see everything Headsup has sent.

## How "normal" works
For the first week Headsup compares against TomTom's typical traffic for that time of day.
After it has 5+ days of its own checks for a place, it switches to the median of **your**
drives at that time (±15 min, same weekday/weekend, last 6 weeks). The status page shows which one it's using.

## Development
```bash
python -m unittest discover -s tests -v   # simulated mornings, no network needed
```
