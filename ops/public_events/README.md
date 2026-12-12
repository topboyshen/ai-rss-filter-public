# Isolated event reader

This optional service renders only radar, daily and weekly event pages. Run it in
a separate process. It overrides the rendering helpers in its own interpreter and
does not load the main dashboard routes. Never import it into an application worker.

Use the same revision of application code and templates as the tested reader.
Set `PUBLIC_EVENTS_IMAGE_ID` to the full content ID of the locally tested image.
Run `bash launch.sh NAME DATABASE_DIRECTORY SOCKET_DIRECTORY fixture` with an
isolated database directory and an empty socket directory. The launcher does not
pull images. Validate the readiness response and all three paths through the Unix
socket before binding a reverse proxy. The example proxy is installation-specific.
It must not forward cookies, credentials, request bodies or unrelated paths.

Mount the **directory** containing the database read-only. The WAL and shared-memory
sidecars must remain visible to SQLite. Never remove those files or bypass locking.
The socket directory is writable and private to the reader and its proxy. The
`live` option changes restart policy only. Keep prior source, templates, image ID,
socket and proxy settings together for rollback. This repository does not deploy
the service automatically.

The four-thread worker permits one build and one waiter per endpoint. At most
three cold requests can enter across all endpoints, leaving capacity for readiness
checks and cache hits. Excess cold requests receive HTTP 503 with a retry delay.
Waiters check the cache again after acquiring the build lock. No database connection is shared across
requests. Only validated successful bodies enter the bounded in-process cache.
Test fixtures should use synthetic data, including a blocked weekly build, concurrent
radar and daily reads, rollover, failed validation, and absent WAL files.
