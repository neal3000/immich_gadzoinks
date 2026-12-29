#!/usr/bin/env bash
# Install and run the Gadzoinks Immich fork. See ./gz.sh help
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DOCKER_DIR="$ROOT/docker"
ENV_FILE="$DOCKER_DIR/.env"
DOCKER=(docker)

say()  { printf '\n==> %s\n' "$*"; }
die()  { printf '\nError: %s\n' "$*" >&2; exit 1; }

usage() {
  cat <<'USAGE'
Usage: ./gz.sh COMMAND

  install [options]   Set everything up and start it. Safe to run again.
      --data DIR        photos and database location (default: ~/immich-gz-data)
      --port N          port to serve on (default: 2281)
      --gpu | --cpu     machine learning on an NVIDIA GPU, or on the CPU (default)
      --pull | --build  use published images, or build from this checkout (default)
      --tagging | --no-tagging
                        tag images automatically by what they show (asks if not given)
  setup               Create the admin account (or log in), enable tags and star
                      ratings, make an API key and give it to the sidecar
  up | down           Start or stop. Data is kept.
  update              git pull, then rebuild (or re-pull) and restart
  status              Show containers
  logs [service]      Follow logs
  dev                 Run the hot-reload development stack on the same port and data
USAGE
}

# --- .env -------------------------------------------------------------------
env_get() {
  [ -f "$ENV_FILE" ] || return 0
  awk -v k="$1" 'index($0, k "=") == 1 { v = substr($0, length(k) + 2) } END { print v }' "$ENV_FILE"
}

env_set() {
  local tmp
  tmp="$(mktemp "$DOCKER_DIR/.env.XXXXXX")"
  K="$1" V="$2" awk '
    index($0, ENVIRON["K"] "=") == 1 { if (!done) print ENVIRON["K"] "=" ENVIRON["V"]; done = 1; next }
    { print }
    END { if (!done) print ENVIRON["K"] "=" ENVIRON["V"] }' "$ENV_FILE" > "$tmp"
  chmod 600 "$tmp"
  mv "$tmp" "$ENV_FILE"
}

need_env() { [ -f "$ENV_FILE" ] || die "not installed yet. Run: ./gz.sh install"; }
port() { local p; p="$(env_get GZ_PORT)"; echo "${p:-2281}"; }

# Tags are written to the library, so automatic tagging is only on if asked for.
# A choice made before is kept.
choose_tagging() {
  local choice="$1" reply
  if [ -z "$choice" ]; then
    [ -z "$(env_get GZ_TAG_ENABLED)" ] || return 0
    if [ ! -t 0 ]; then
      echo "Automatic tagging is off. Turn it on with: ./gz.sh install --tagging"
      return 0
    fi
    say "Automatic tagging"
    echo "Adds tags such as ai/beach to every image, by looking at it. Runs in the background"
    echo "on the CPU, about 1.7 images a second, and downloads a 400 MB model."
    read -r -p "Turn on automatic tagging? [y/N] " reply
    case "$reply" in [yY]*) choice=1 ;; *) choice=0 ;; esac
  fi
  env_set GZ_TAG_ENABLED "$choice"
}

# --- docker -----------------------------------------------------------------
need_docker() {
  if ! command -v docker >/dev/null; then
    [ "$(uname -s)" = Linux ] || die "Docker is not installed. On a Mac: brew install --cask orbstack"
    say "Docker is not installed"
    read -r -p "Install it now with the official script from get.docker.com? [y/N] " reply
    case "$reply" in [yY]*) ;; *) die "Docker is required" ;; esac
    curl -fsSL https://get.docker.com | sudo sh
    sudo usermod -aG docker "$USER"
    echo "Added $USER to the docker group; that applies from your next login."
  fi
  if ! docker info >/dev/null 2>&1; then
    [ "$(uname -s)" = Linux ] || die "Docker is installed but not running. Start it, then try again."
    echo "Docker needs root in this shell, using sudo."
    DOCKER=(sudo --preserve-env=IMMICH_VERSION docker)
    "${DOCKER[@]}" info >/dev/null || die "cannot reach the Docker daemon"
  fi
  "${DOCKER[@]}" compose version >/dev/null 2>&1 || die "the Docker Compose plugin is missing"
}

# Machine learning must match the Immich version this fork is based on.
IMMICH_VERSION="v$(sed -n 's/^ *"version": *"\([^"]*\)".*/\1/p' "$ROOT/server/package.json" | head -1)"
export IMMICH_VERSION

prod() {
  local files=(-f "$DOCKER_DIR/docker-compose.gadzoinks.yml")
  [ "$(env_get GZ_ML)" != cuda ] || files+=(-f "$DOCKER_DIR/docker-compose.gadzoinks.cuda.yml")
  [ -z "${GZ_COMPOSE_EXTRA:-}" ] || files+=(-f "$GZ_COMPOSE_EXTRA")
  "${DOCKER[@]}" compose --env-file "$ENV_FILE" "${files[@]}" "$@"
}

dev() {
  "${DOCKER[@]}" compose --env-file "$ENV_FILE" -f "$DOCKER_DIR/docker-compose.dev.yml" \
    -f "$DOCKER_DIR/docker-compose.gadzoinks.dev.yml" "$@"
}

# Two Postgres containers on one data directory will corrupt it.
check_data_free() {
  local pg id name mounts
  pg="$(env_get UPLOAD_LOCATION)/postgres"
  for id in $("${DOCKER[@]}" ps -q); do
    mounts="$("${DOCKER[@]}" inspect -f '{{range .Mounts}}{{println .Source}}{{end}}' "$id")"
    if grep -qxF "$pg" <<<"$mounts"; then
      name="$("${DOCKER[@]}" inspect -f '{{index .Config.Labels "com.docker.compose.project"}} {{.Name}}' "$id")"
      case "$name" in "$1 "*) ;; *) die "$pg is already in use by $name. Stop that first." ;; esac
    fi
  done
}

# Stop early if something else has the port. This stack's own Caddy does not count.
check_port() {
  local p row project name ports holder=''
  p="${1:-$(port)}"
  case "$p" in ''|*[!0-9]*) die "'$p' is not a port number" ;; esac
  while IFS='|' read -r project name ports; do
    case "$ports" in
      *":$p->"*)
        case "$project" in immich-gadzoinks|immich-dev) return 0 ;; esac
        holder="the Docker container $name" ;;
    esac
  done < <("${DOCKER[@]}" ps --format '{{.Label "com.docker.compose.project"}}|{{.Names}}|{{.Ports}}')
  if [ -z "$holder" ]; then
    if command -v ss >/dev/null; then
      row="$(ss -Hltnp "sport = :$p")"
      # Without root, ss shows other users' sockets but not the program's name.
      if [ -n "$row" ]; then
        holder="$(sed -n 's/.*users:(("\([^"]*\)",pid=\([0-9]*\).*/\1 (pid \2)/p' <<<"$row" | head -1)"
        [ -n "$holder" ] || holder="another program (sudo ss -ltnp | grep :$p shows which)"
      fi
    elif command -v lsof >/dev/null; then
      holder="$(lsof -nP -iTCP:"$p" -sTCP:LISTEN 2>/dev/null | awk 'NR == 2 { print $1 " (pid " $2 ")" }')" || true
    fi
  fi
  [ -z "$holder" ] || die "port $p is already used by $holder.
Pick another port:  ./gz.sh install --port $((p + 1))
Or, if it is a Caddy from an earlier manual install, remove its :$p block and reload it."
}

start() {
  dev down --remove-orphans >/dev/null 2>&1 || true
  check_data_free immich-gadzoinks
  check_port
  say "Starting (the first start can take a few minutes)"
  if ! prod up -d --remove-orphans --wait --wait-timeout 900; then
    prod ps -a
    die "something did not start. Look at: ./gz.sh logs"
  fi
  say "Running at http://$(hostname):$(port)"
}

fetch_images() {
  if [ "$(env_get GZ_TAG)" = local ]; then
    say "Building the server, web app and sidecar"
    prod build immich-server gadzoinks
  else
    say "Pulling images"
    prod pull
  fi
}

# --- commands ---------------------------------------------------------------
cmd_install() {
  local data='' port_arg='' ml='' tag='' tagging='' fresh=0
  while [ $# -gt 0 ]; do
    case "$1" in
      --data) data="${2:?--data needs a directory}"; shift ;;
      --port) port_arg="${2:?--port needs a number}"; shift ;;
      --gpu) ml=cuda ;;
      --cpu) ml=cpu ;;
      --pull) tag=latest ;;
      --build) tag=local ;;
      --tagging) tagging=1 ;;
      --no-tagging) tagging=0 ;;
      *) usage; die "unknown option $1" ;;
    esac
    shift
  done
  need_docker
  check_port "$port_arg"

  [ -f "$ENV_FILE" ] || fresh=1
  [ -n "$data" ] || data="$(env_get UPLOAD_LOCATION)"
  [ -n "$data" ] || data="$HOME/immich-gz-data"
  mkdir -p "$data" || die "cannot create $data. Create it with sudo and chown it to $USER first."
  data="$(cd "$data" && pwd)"

  if [ "$fresh" = 1 ]; then
    [ ! -e "$data/postgres" ] || die "$data already has a database, but there is no docker/.env here.
Copy docker/.env from the old install so the database password matches."
    say "Writing docker/.env"
    (umask 077; cat > "$ENV_FILE" <<ENV
UPLOAD_LOCATION=$data
DB_PASSWORD=$(od -An -tx1 -N16 /dev/urandom | tr -d ' \n')
DB_USERNAME=postgres
DB_DATABASE_NAME=immich
IMMICH_API_KEY=
GZ_PORT=2281
GZ_ML=cpu
GZ_TAG=local
ENV
    )
  fi
  env_set UPLOAD_LOCATION "$data"
  [ -z "$port_arg" ] || env_set GZ_PORT "$port_arg"
  [ -z "$ml" ] || env_set GZ_ML "$ml"
  [ -z "$tag" ] || env_set GZ_TAG "$tag"
  [ -n "$(env_get GZ_TAG)" ] || env_set GZ_TAG local
  mkdir -p "$data/photos" "$data/postgres"
  choose_tagging "$tagging"

  if [ "$(env_get GZ_ML)" = cuda ]; then
    grep -qi nvidia <<<"$("${DOCKER[@]}" info 2>/dev/null)" ||
      die "Docker has no NVIDIA runtime. Install the NVIDIA Container Toolkit, or use --cpu."
  fi

  fetch_images
  start
  if [ -z "$(env_get IMMICH_API_KEY)" ]; then
    if [ -t 0 ]; then cmd_setup; else echo "Next: ./gz.sh setup"; fi
  fi
}

cmd_setup() {
  need_env; need_docker
  command -v python3 >/dev/null || die "setup needs python3"
  local email password name key
  say "Admin account (created if this is a new server, otherwise log in)"
  read -r -p "Email: " email
  read -r -s -p "Password: " password; echo
  name="${email%%@*}"
  key="$(GZ_URL="http://localhost:$(port)" GZ_EMAIL="$email" GZ_PASS="$password" GZ_NAME="$name" python3 - <<'PY'
import json, os, socket, sys, urllib.error, urllib.request
base = os.environ["GZ_URL"] + "/api"

def call(method, path, body=None, token=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(base + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=30) as r:
            return json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        sys.exit(f"{method} {path} failed: {e.code} {e.read().decode(errors='replace')}")
    except OSError as e:
        sys.exit(f"cannot reach {base}: {e}")

login = {"email": os.environ["GZ_EMAIL"], "password": os.environ["GZ_PASS"]}
if not call("GET", "/server/config")["isInitialized"]:
    call("POST", "/auth/admin-sign-up", {**login, "name": os.environ["GZ_NAME"]})
token = call("POST", "/auth/login", login)["accessToken"]
call("PUT", "/users/me/preferences",
     {"tags": {"enabled": True, "sidebarWeb": True}, "ratings": {"enabled": True}}, token)
key = call("POST", "/api-keys", {"name": "gadzoinks " + socket.gethostname(), "permissions": ["all"]}, token)
print(key["secret"])
PY
)" || die "setup did not finish"
  env_set IMMICH_API_KEY "$key"
  if [ -n "$(dev ps -q 2>/dev/null)" ]; then
    dev up -d --no-deps gadzoinks
  else
    prod up -d --no-deps gadzoinks
  fi
  say "Done. In ComfyUI's Gadzoinks settings use:"
  printf '  host     %s (or localhost on this machine)\n  port     %s\n  API key  %s\n' "$(hostname)" "$(port)" "$key"
}

cmd_dev() {
  need_env; need_docker
  command -v mise >/dev/null || die "dev needs mise. Install it with: curl https://mise.run | sh"
  prod down
  check_data_free immich-dev
  check_port
  say "Building plugins"
  (cd "$ROOT" && mise trust && mise run //:plugins)
  say "Starting the development stack"
  COMPOSE_BAKE=true dev up -d --build --remove-orphans
  say "Starting at http://$(hostname):$(port). Go back to the normal stack with: ./gz.sh up"
  dev logs -f immich-server immich-web gadzoinks
}

cmd="${1:-help}"; [ $# -eq 0 ] || shift
case "$cmd" in
  install) cmd_install "$@" ;;
  setup)   cmd_setup ;;
  up)      need_env; need_docker; start ;;
  down)    need_env; need_docker; prod down; dev down ;;
  update)  need_env; need_docker; git -C "$ROOT" pull --ff-only; fetch_images; start ;;
  status)  need_env; need_docker; prod ps -a; dev ps -a ;;
  logs)    need_env; need_docker
           if [ -n "$(dev ps -q 2>/dev/null)" ]; then dev logs -f --tail 100 "$@"; else prod logs -f --tail 100 "$@"; fi ;;
  dev)     cmd_dev ;;
  help|-h|--help) usage ;;
  *) usage; die "unknown command $cmd" ;;
esac
