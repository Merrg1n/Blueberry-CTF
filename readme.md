# Blueberry CTF

A CTF platform developed for the Lilac team. Designed for competitions with ~500 players.

Features:

- Private containers & private flags for each player
- Multiple tasks in one problem

Intro: [Blueberry CTF 的设计、实现和反思](https://www.ruanx.net/blueberry-ctf/)

![p1](https://github.com/Ruanxingzhi/Blueberry-CTF/assets/16996226/22def8f7-dd68-4e69-94b2-6e880d4e4741)

![p2](https://github.com/Ruanxingzhi/Blueberry-CTF/assets/16996226/65d8737f-ac36-4018-ab9f-2e78eb7826d7)


## Start

```bash
python3 env-gen.py
docker compose up -d
```

Blueberry must run behind a reverse proxy. For nginx:

```bash
cp deploy/nginx.conf /etc/nginx/sites-available/default
nginx -t
nginx -s reload
```

For caddy:

```bash
cp deploy/Caddyfile /etc/caddy/Caddyfile
caddy reload --config /etc/caddy/Caddyfile
```

See `.env` for the admin password. A fresh database starts with no problems.

Demo challenge `runma`:

```bash
cd problems/runma
docker compose build
```

The sample uses Compose. Its Docker config is
`{"compose_file":"runma/docker-compose.yml"}`; add one dynamic flag task with
`def check(s): return s == dynamic_flag` when testing it on the platform.

For deployment with prebuilt images, use `deploy/docker-compose.yml` with
`--env-file .env`. It runs PostgreSQL, Web and the instance manager, persists
database/uploads, and binds Web to `127.0.0.1:11451` for the supplied reverse
proxy configuration. It does not expose PostgreSQL or run Adminer.

## Compose instances

Build challenge images before the competition, in the challenge directory under
`problems/`:

```bash
docker compose build
```

Set the problem's `docker_config` to a JSON object with a path relative to
`problems/`:

```json
{"compose_file": "deep_dive-pivot/docker-compose.yml"}
```

Rebuild the instance manager after updating its Dockerfile. It needs the Docker
CLI, Compose plugin, Docker socket and the read-only `/problems` mount provided
by the platform's Compose file. No database schema changes are needed.

Each instance gets its own Compose project, containers, networks and named
volumes. Only services with `ports` are reachable through host ports, which are
allocated from `INSTANCE_PORT_START` through `INSTANCE_PORT_END` (exclusive).
Keep deeper networks `internal: true`; use service DNS names and automatic
subnets instead of fixed IPs, IPAM subnets or external networks/volumes.
Explicit container, network and volume names are replaced per instance.
Bind mounts refer to host files and are shared; use named volumes for writable
instance data. Relative bind mounts under `problems/` are resolved to their
Docker host paths automatically.

Declare each flag only on the service that needs it, for example
`environment: {FLAG2: "${FLAG2}"}`. The instance manager substitutes that player's
flags before starting Compose and preserves other environment variables.
Images must already exist locally: launching never builds or pulls them.
Services without limits default to 0.25 CPU and 256 MiB of memory.

Startup waits for service health checks, rolls back failed instances and
releases their allocated ports. Expiration and manager restart remove the
whole project, including networks and volumes. Startup timeouts can be set via
`INSTANCE_START_TIMEOUT` (default 180 seconds) and
`INSTANCE_COMPOSE_TIMEOUT` (default 240 seconds).
The instance manager processes launch requests sequentially, so a slow health
check delays later launches and expiration cleanup.

Run Docker integration tests from `instance-manager/` with `python:3.13-slim`
already available locally:

```bash
COMPOSE_INTEGRATION_TEST=1 python3 -m unittest test_compose -v
```

Tests use unique project names and a mocked database connection.
