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
(`/etc/storage-api/secrets.env`, `/etc/cloud-secrets/*.env`).

The workers do not load `/etc/cloud-api-federation.env` (#7509, 19.12.2026):
they read none of its names, and being loaded last it could have overwritten
their own `OPENAI_API_KEY`. The drop-ins `federation-env.conf` of
celery-worker, storage-ai-worker and storage-safety-worker are gone; copies lie
in `/var/backups/storage-api/7509-federation-env-20261219/`. Way back: copy
them into `<unit>.service.d/federation-env.conf`, `daemon-reload`, restart
(rehearsed on 19.12.2026: back 07:30:26Z, forward 07:30:42Z, all three active).

Not mirrored here: `storage-api.service` (main service), `storage-safety-worker`,
`storage-embeddings-worker`. Exception: `storage-api.service.d/70-reference-roots-4561.conf`
(#4561) carries the reference roots of arkserver, which were defaults in the
code until 01.12.2026. It must be on the host before a release with #4561.

`celery-beat` was taken out on 30.11.2026 (#4426): it had no scheduled task,
ran as root and is disabled on arkserver. Scheduled jobs of storage-api run
from cron (`/etc/cron.d/storage-ttl-cleanup`) and their own units
(storage-cache-cleanup, storage-opencloud-sync). A future periodic Celery task
gets a new beat unit with the broker from `secrets.env` and
`User=storageworker`; the old unit is in git history and in
`/root/backups/4426-celery-beat-20261130T084201Z/`.

`storage-upstream-sync.service` and `.timer` (#6448, Projekt 72) sync the
release albums of trusted upstreams. They are new in the repo first and are
installed with the release that brings `storage/upstreams.py`.
`storage-webseiten-sync.service` and `.timer` (#6443) publish Drive areas
marked `"art": "webseite"` in `/etc/opencloud-views.d`.

## oneal (aiserver)

`oneal/celery-worker.service` mirrors `/etc/systemd/system/celery-worker.service`
on oneal (30.11.2026, #4157). It consumes `celery,ai_analysis,transcoding`
only. With `embeddings` in `-Q` the prefork pool deadlocked: `vector_store.py`
creates the Chroma client at import in the parent, the forked children inherit
held locks (same cause as on arkserver, where embeddings run in a separate
`--pool=solo` worker). Since 26.11. 05:52Z one `generate_embedding` task held
both pool processes, so the whole worker stood still.

oneal has no embeddings worker on purpose (Cloud, 30.11.): embeddings and
style search there are meant to be switched off. Tasks routed to the
`embeddings` queue stay in Redis unprocessed. If oneal ever needs embeddings,
add a separate worker with `--pool=solo -Q embeddings`, never put the queue
back into this prefork worker.

Backup of the previous unit on oneal:
`/root/backups/oneal-celery-worker-20261130T105743Z/`.
