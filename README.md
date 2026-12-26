# Class Alerts

Watches a fitness studio's public class schedule and sends a push notification when a class that was full has an open spot.

Runs on GitHub Actions. Personal settings are stored as repository secrets, never in files:

- `STUDIO_URL`: the studio's public schedule page
- `WATCH_JSON`: days and time windows to watch, e.g. `[{"days":["Mon","Tue"],"from":"06:00","to":"09:30"}]`
- `NTFY_TOPIC`: the private ntfy topic that receives alerts

## Padel clinics (padel.py)

Reads each clinic's public page on bookings.padel.haus and pushes an alert when a session flips from "full" to "open".
Everything personal lives in one secret, `PADEL_CONFIG` (JSON: ntfy topic, clinic page links, time windows).
If that secret is missing, padel.py does nothing.
