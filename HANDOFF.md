# Headsup notes

Short working notes. Decisions and why; current status at the bottom.

## v0.8.0 (Dec 2026): phone notification polish + smoother running
- **Coloured notification icons** (Android large icon, via ntfy `icon`): `headsup/web/icon-{go,late,wake,weather,snooze,info}.png`,
  192 px, ~4 KB each. SVG sources sit beside them. Loaded from raw.githubusercontent.com on `main`, so new icons only
  show once merged. `icon-day.png` stays square (iPhone home-screen icon); `icon-info.png` is its rounded copy for alerts.
  To remake a PNG: render the SVG at 256 px (headless Chromium), resize to 192, quantize to 256 colours.
- **Follow-ups replace the first alert**: slow / worse / cleared for one person+route+day share an ntfy `sequence_id`
  (ntfy 2.16+; header form is `X-Sequence-ID`). Older servers that answer 400 get the message again without it;
  older apps just show a second notification, as before. Field name came from search results quoting docs.ntfy.sh
  (that site isn't reachable from the cloud sessions).
- **ntfy send retries once** after a network error or 5xx/429 (3 s wait). 4xx (bad topic/token) fails at once.
- **Bad addresses**: a failed geocode is retried every 30 min, not every minute (it was burning TomTom quota). Saving settings retries at once.
- **Weather outage**: a failed open-meteo lookup is remembered for 10 min so ticks don't each wait 10 s.
- **/health** no longer does traffic/weather lookups (Docker healthcheck has a 10 s timeout).
- **Store**: every SQLite query goes through one lock (web page and loop share the connection).
- **Address search country** follows the holidays setting (US/GB/CA), else the timezone; was always US.
- Not done (ideas): emoji on action buttons (risk of truncation on Android); markdown bodies (couldn't confirm the Android
  notification itself renders it; plain text is safe); map/chart image attachments (would expose the TomTom key or need uploads).

## Status
- v0.8.0 on branch `claude/confident-fermat-qbfxwq`, unit tests pass (70). Not merged yet.
