# systemd units (arkserver)

These files mirror what runs on arkserver under `/etc/systemd/system/`,
including the drop-ins in `<unit>.service.d/`. Taken from the host on
25.11.2026 (#3902): the host was the valid state, the repo copies were an old
installation (`/opt/repos/storage-api`, `TRANSCODING_RESPONSE_MODE=zip`,
tenant `arkturian`).

No deploy step installs them; `deploy.yml` writes only the pdrei storage-api
unit. A change on the host goes into this folder in the same step, and a
change here is rolled out by hand (copy, `systemctl daemon-reload`, restart).

Secrets stay out: units reference `EnvironmentFile=` paths only
(`/etc/storage-api/secrets.env`, `/etc/cloud-secrets/*.env`,
`/etc/cloud-api-federation.env`).

Not mirrored here: `storage-api.service` (main service), `storage-safety-worker`,
`storage-embeddings-worker`.

`celery-beat` was taken out on 30.11.2026 (#4426): it had no scheduled task,
ran as root and is disabled on arkserver. Scheduled jobs of storage-api run
from cron (`/etc/cron.d/storage-ttl-cleanup`) and their own units
(storage-cache-cleanup, storage-opencloud-sync). A future periodic Celery task
gets a new beat unit with the broker from `secrets.env` and
`User=storageworker`; the old unit is in git history and in
`/root/backups/4426-celery-beat-20261130T084201Z/`.
