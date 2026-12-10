# Installing Immich + Gadzoinks on macOS (Apple Silicon)

This runs the Gadzoinks fork on a Mac using the prod-style build
(`docker/docker-compose.prod.yml`, server and web served together on 2283),
plus the `gadzoinks` sidecar on 2289 and Caddy on 2281:

```
:2281  /gz/*  -> gadzoinks sidecar (2289)
       else   -> immich-server    (2283)
```

Use port 2281 in the web browser, the apps, and the ComfyUI Gadzoinks settings.

Shell commands below contain no inline comments, so they paste cleanly into zsh.

---

## 1. Install the tools

Homebrew, if not already installed:

```
/bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
```

Docker runtime: **OrbStack** is recommended over Docker Desktop. It is faster on
bind mounts, lighter on memory, and shares `/etc`, which the compose file's
`/etc/localtime` mount needs (on Docker Desktop that mount often fails and the
line has to be removed).

```
brew install --cask orbstack
brew install git caddy
open -a OrbStack
```

Finish OrbStack's first-run prompts, then check Docker:

```
docker run --rm hello-world
```

## 2. Get the fork

```
mkdir -p ~/immich-library/photos ~/immich-library/postgres
cd ~
git clone https://github.com/neal3000/immich_gadzoinks.git immich-gz
cd immich-gz
git checkout immich_gadzoinks_v3
cd docker
cp example.env .env
```

Edit `docker/.env`. Use the full path; `~` is not expanded in `.env`:

```
UPLOAD_LOCATION=/Users/YOURNAME/immich-library
DB_PASSWORD=pick-something-alphanumeric
DB_USERNAME=postgres
DB_DATABASE_NAME=immich
GADZOINKS_URL=http://gadzoinks:2289
IMMICH_URL=http://immich-server:2283
IMMICH_API_KEY=
```

Notes:

- The prod compose file mounts `${UPLOAD_LOCATION}/photos` as `/data` and keeps
  Postgres in `${UPLOAD_LOCATION}/postgres`.
- `IMMICH_URL` must use the compose service name. The sidecar's default
  (`localhost:2281`) points at the container itself, not the Mac.
- `IMMICH_API_KEY` is filled in after first login (step 6).
- Keep `~/immich-library` on the internal drive or an APFS external. Postgres
  does not behave on exFAT or network shares.

## 3. Add the sidecar to the prod stack

`docker-compose.prod.yml` does not include the `gadzoinks` service (only the dev
file does). Add it with an override file in `docker/`:

```
cat > docker-compose.gz.yml <<'EOF'
services:
  gadzoinks:
    build: ./gadzoinks
    container_name: gadzoinks
    restart: unless-stopped
    env_file:
      - .env
    volumes:
      - gz-models:/models
    ports:
      - '2289:2289'
    depends_on:
      - database
      - immich-server

volumes:
  gz-models:
EOF
```

The `gz-models` volume keeps the tagger model (~400 MB) between rebuilds.

## 4. Build and start

```
docker compose -f docker-compose.prod.yml -f docker-compose.gz.yml build immich-server immich-machine-learning gadzoinks
docker compose -f docker-compose.prod.yml -f docker-compose.gz.yml up -d database redis immich-server immich-machine-learning
```

The first build compiles the server and web natively for ARM64 and takes a while.

Start the sidecar **after** the server is up. Its startup schema check
references Immich's `asset` table and exits if that table does not exist yet:

```
docker compose -f docker-compose.prod.yml -f docker-compose.gz.yml up -d gadzoinks
docker logs -f gadzoinks
```

Wait for `Schema OK`.

Prometheus and Grafana from the prod file are not needed and are not started.

Optional: if the machine-learning service has no fork changes, point it at the
stock `ghcr.io/immich-app/immich-machine-learning` image instead of building it.
ML runs CPU-only under Docker on macOS.

## 5. Caddy on 2281

Homebrew's Caddy service reads **`/opt/homebrew/etc/Caddyfile`**. Keep the real
file in `/opt/homebrew/etc/caddy/` and symlink it, so there is only one file to
edit:

```
mkdir -p /opt/homebrew/etc/caddy
cat > /opt/homebrew/etc/caddy/Caddyfile <<'EOF'
:2281 {
    handle /gz/* {
        reverse_proxy localhost:2289
    }
    handle {
        reverse_proxy localhost:2283
    }
}
EOF
ln -sf /opt/homebrew/etc/caddy/Caddyfile /opt/homebrew/etc/Caddyfile
caddy validate --config /opt/homebrew/etc/Caddyfile
brew services restart caddy
```

If a Caddyfile already exists, look at it first and append the `:2281` block
instead of overwriting it.

Check it:

```
brew services list | grep caddy
lsof -nP -iTCP:2281 -sTCP:LISTEN
```

### Caddy troubleshooting

- `brew services list` shows `error`: read the log and the config path the
  service uses.
  ```
  tail -30 /opt/homebrew/var/log/caddy.log
  grep -A6 ProgramArguments ~/Library/LaunchAgents/sh.brew.caddy.plist
  ```
  A missing `/opt/homebrew/etc/Caddyfile` makes it exit with status 1; the
  symlink above fixes that.
- Port 80 redirects to HTTPS, or an old config seems to be served: a Caddy
  started by hand (`caddy start`) is still running. Stop it with `caddy stop`
  (or reboot), then `brew services restart caddy`. Any site block with a
  hostname makes Caddy listen on 80 and redirect to HTTPS automatically.
- Browsers cache that 308 redirect. Use a private window or type `http://`
  explicitly.
- To debug interactively:
  ```
  brew services stop caddy
  caddy run --config /opt/homebrew/etc/caddy/Caddyfile
  ```

## 6. First login

1. Open `http://localhost:2281` and create the admin account.
2. Account settings: enable Star Rating and Tags.
3. Create an API key, put it in `IMMICH_API_KEY` in `docker/.env`, and recreate
   the sidecar so it picks it up:
   ```
   docker compose -f docker-compose.prod.yml -f docker-compose.gz.yml up -d --force-recreate gadzoinks
   ```
4. In ComfyUI's Gadzoinks settings, use the Mac's address and port 2281.

Quick checks: `http://localhost:2283` (Immich direct),
`http://localhost:2289/gz/architectures` (sidecar direct),
`http://localhost:2281` (through Caddy).

---

## Restoring a backup instead of starting fresh

Skip creating an admin in step 6.

1. Copy the backed-up originals into `~/immich-library/photos`. Both the dev and
   prod compose files mount `${UPLOAD_LOCATION}/photos` as `/data`, so stored
   paths still match.
2. In step 4, start only the database, then restore the dump:
   ```
   docker compose -f docker-compose.prod.yml -f docker-compose.gz.yml up -d database
   sleep 10
   gunzip --stdout immich-db.sql.gz | sed "s/SELECT pg_catalog.set_config('search_path', '', false);/SELECT pg_catalog.set_config('search_path', 'public, pg_catalog', true);/g" | docker exec -i immich_postgres psql --dbname=postgres --username=postgres
   ```
3. Bring up `redis`, `immich-server` and `immich-machine-learning`, then
   `gadzoinks` last. The `gz_*` tables come back with the dump.

Restore onto the same fork version that produced the dump; upgrade afterwards.

## Day-to-day

```
cd ~/immich-gz/docker
docker compose -f docker-compose.prod.yml -f docker-compose.gz.yml ps
docker compose -f docker-compose.prod.yml -f docker-compose.gz.yml logs -f immich-server
docker compose -f docker-compose.prod.yml -f docker-compose.gz.yml down
```

After pulling new code:

```
git pull
docker compose -f docker-compose.prod.yml -f docker-compose.gz.yml build immich-server gadzoinks
docker compose -f docker-compose.prod.yml -f docker-compose.gz.yml up -d
```
