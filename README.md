# LM Studio dashboard
![alt text](image.png)
Local-only view of what LM Studio is doing now and has done before: models, input / cached /
output tokens, speed and usage.

    cp .env.example .env             # then set TZ in it
    docker compose up -d --build     # then open http://localhost:8420

The container restarts with Docker. It sees only LM Studio's `server-logs` folder, read-only, and
is published on 127.0.0.1 only. History is in the `lmstudio-dashboard_data` volume, which
`docker compose down` keeps and `docker compose down -v` deletes. Settings are in `.env`:

- `TZ` must match this Mac's timezone, because LM Studio logs local times.
- `LMSTUDIO_PORT` must match LM Studio's server port.

To run it without Docker (stop the container first, they share a port):

    python3 server.py

That needs only Python 3.9+. Options: `--port`, `--db`, and `LMSTUDIO_HOME` if LM Studio's folder has moved.
Tests: `python3 -m unittest`.

## How it works

`ingest.py` tails `~/.lmstudio/server-logs` into SQLite (the volume, or `data/` without Docker). It catches up on anything
logged while it was off, as long as those log files still exist. `server.py` serves the page on
127.0.0.1 and asks LM Studio which models exist and are loaded. That check adds two lines to LM
Studio's own log every 15 seconds while the page is open, and every 5 minutes otherwise.

To rebuild from the logs, run `docker compose down -v` (or delete `data/`) and start again. History older than the oldest log is lost.

## Backups

Once a week the dashboard writes `backups/metrics-YYYY-MM-DD.sqlite`, checks it, and keeps the newest 8.
If it was off when one was due, it makes one on the next start. The page header shows the last
backup, or the error if one failed. To back up now (replaces today's file if there is one):

    docker compose exec dashboard python -c "import backup; print(backup.run_if_due('/data/metrics.sqlite', '/backups', every=0))"

To restore one (this replaces the current history):

    docker compose stop
    docker compose run --rm --no-deps -T dashboard sh -c \
      'rm -f /data/metrics.sqlite-wal /data/metrics.sqlite-shm; cat > /data/metrics.sqlite' < backups/metrics-YYYY-MM-DD.sqlite
    docker compose up -d

It then catches up from LM Studio's logs, as far back as they still exist.

## What the numbers mean

- **Cached** = prompt tokens - prompt tokens the engine evaluated. LM Studio doesn't report it directly.
- **Cache use unknown**: cancelled requests log no breakdown. Their input and output counts are approximate.
- **Reasoning** is only logged for non-streamed requests, so totals are a minimum.
- **MLX models** don't log tokens as they are generated, so "Now" shows prompt progress and then only
  how long it has been generating. Speeds (marked ≈) come from the log's one-second clock: rough for a
  short request, sound as an average. Streamed requests have no output token count, so output totals
  leave them out and the page says how many were not counted.
- **Splash** is an engine LM Studio can pick by itself instead of MLX; the page shows which engine each
  loaded model is on. It logs exact speeds, cache use and output counts, streamed or not, but only when
  a request ends, so "Now" shows the same as for MLX.
- MLX unloads aren't logged either. "Models in memory" ends them when LM Studio stops listing the model,
  which is noticed within 15 seconds with the page open and 5 minutes otherwise.
- Requests are charted at the time they finished.
- LM Studio must have file logging and verbose logging on (both are on now).

Prompts are not copied into the database. Each row stores where its raw request and response sit in
the log (`file`, `req_off`, `req_len`, `res_*`). LM Studio shortens long prompt text in those logs.