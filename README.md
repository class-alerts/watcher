# Class Alerts

Watches a fitness studio's public class schedule and sends a push notification when a class that was full has an open spot.

Runs on GitHub Actions. Personal settings are stored as repository secrets, never in files:

- `STUDIO_URL`: the studio's public schedule page
- `WATCH_JSON`: days and time windows to watch, e.g. `[{"days":["Mon","Tue"],"from":"06:00","to":"09:30"}]`
- `NTFY_TOPIC`: the private ntfy topic that receives alerts

## Padel clinics (padel.py)

Watches the public padel.haus schedule and pushes an alert when a full clinic ("0 spots left") opens up.
Everything personal lives in one secret, `PADEL_CONFIG` (JSON: ntfy topic, locations, clinic filter, time windows).
If that secret is missing, padel.py does nothing.
