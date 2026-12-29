# Gadzoinks — ComfyUI × Immich Metadata Bridge

A set of custom ComfyUI nodes and Immich patches. A ComfyUI node saves images directly into Immich. With the Immich patches applied, generation metadata is stored in the Immich DB and surfaces in the asset viewer — displayed and searchable.

---

## What it does

Images generated in ComfyUI are uploaded directly to Immich.
On a patched Immich instance, the full generation metadata — prompt, model, seed, sampler, steps, CFG, LoRA — is stored in the database, shown in the asset viewer, and available as search filters.

**Pipeline:**

```
Comfyui + comfyui_gprompts [custom node pack]  → Save to Immich node -> Immich server
```
If you have a normal unpatched Immich server then images are uploaded with optional tags and album.
If you have a patched Immich server then the image metadata is stored in the DB and can be displayed and used for searching.
![Immich asset viewer showing Gadzoinks AI Generation metadata panel](images/image2.png)

---

## Custom Nodes — comfyui_gprompts

Install via **ComfyUI Manager**, or manually from:

- Registry: https://registry.comfy.org/nodes/gprompts
- GitHub: https://github.com/GadzoinksOfficial/comfyui_gprompts

The `comfyui_gprompts` node pack contains a few helpful nodes along with save to immich server. gprompts is a powerful prompt expansion tool, and string formatter let you build strings from multiple sources and system variables (date, hostname,OS name...)

---

## Vanilla vs Patched Immich

| Feature                        | Standard Immich | Gadzoinks Immich |
|------------------------------- |:-:|:-:|
| Image saved to library         | ✓ | ✓ |
| Album assignment               | ✓ | ✓ |
| Tags applied                   | ✓ | ✓ |
| Prompt and gen data stored     | ✗ | ✓ |
| Model / lora stored            | ✗ | ✓ |
| AI Generation panel in viewer  | ✗ | ✓ |
| Download Workflow button       | ✗ | ✓ |
| Search by prompt, model, LoRA  | ✗ | ✓ |

---

## Asset Viewer — Metadata Panel

![Immich asset viewer showing Gadzoinks AI Generation metadata panel](images/image1.png)

---

## Search — AI Generation Filters

Immich search extended with AI Generation fields: prompt text, architecture, model, and LoRA.

![Immich search dialog showing AI Generation filter fields](images/search.png)

---

## System Architecture

```
┌─────────────────────────────────────────────────────┐
│  ComfyUI                                            │
│  ┌─────────────────────────────────────────────┐    │
│  │  comfyui_gprompts node pack                 │    │
│  │  GPrompts · String Formatter· Save to Immich│    │
│  └─────────────────────────────────────────────┘    │
└───────────────────────┬─────────────────────────────┘
                        │ HTTP to Immich host
                        ▼
┌─────────────────────────────────────────────────────┐
│  Caddy (reverse proxy)                              │
│  /gz/*  ──────────────────► Gadzoinks server        │
│  everything else  ────────► Immich (unchanged)      │
└───────┬───────────────────────────────┬─────────────┘
        │ /gz REST calls                │ standard Immich API
        ▼                               ▼
┌───────────────────┐        ┌──────────────────────┐
│  Gadzoinks server │        │  Immich              │
│  (Docker)         │        │  (Docker, unmodified)│
│  FastAPI          │        └──────────────────────┘
│  metadata ingest  │
│  XMP sidecar      │
└───────┬───────────┘
        │ SQL write
        ▼
┌─────────────────────────────────────────────────────┐
│  Postgres                                           │
│  assets (Immich)  ·  gz_generation_metadata         │
└───────────────────────┬─────────────────────────────┘
                        │ read on panel open
                        ▼
┌─────────────────────────────────────────────────────┐
│  Immich Web (patched frontend)                      │
│  Asset Viewer  ·  Searching  ·  AI Generation panel │
│  Download Workflow button                           │
└─────────────────────────────────────────────────────┘
```


---

## Components

### docker-compose.gz.yml
- Adds the Gadzoinks FastAPI server as a Docker service alongside the Immich stack
- Shares the Immich Postgres instance; mounts the Immich upload volume for sidecar writing
- Adds Caddy as the reverse proxy service

### Caddyfile
- `/gz/*` routed to the Gadzoinks FastAPI server container
- All other requests forwarded to the standard Immich server unchanged

### gz-server/main.py
- FastAPI app handling `POST /gz/metadata` — receives and stores generation metadata
- Writes metadata to a dedicated Postgres table keyed by Immich asset ID
- Writes XMP sidecar file into the Immich upload directory for the asset

### gz-server/schema.sql
- Postgres table `gz_generation_metadata` linked to Immich `assets` by asset ID
- Columns: `prompt`, `model`, `seed`, `steps`, `cfg`, `sampler`, `generated_on`, `workflow_json`

### immich-patch/AIGenerationDetail.svelte
- New Svelte component added to the Immich asset detail panel
- Fetches metadata from `GET /gz/metadata/:assetId` and renders it in the viewer
- "Download Workflow" button — retrieves and downloads the stored workflow JSON
- Only rendered when a metadata record exists for the asset

---

## Moving a library between servers

[gzsync](https://github.com/neal3000/gzsync) copies photos, tags, albums and all Gadzoinks
data from one server to another, skipping duplicates. It works over HTTP with Immich API keys.
The sidecar endpoints it uses are documented in [docker/gadzoinks/MIGRATE_API.md](docker/gadzoinks/MIGRATE_API.md).

---

## License

GNU General Public License v3.0 — see [LICENSE](LICENSE)

---

## Quick install

One script runs the whole stack in Docker: Immich with the patched web app, the Gadzoinks
sidecar, Postgres, machine learning and Caddy. Only port 2281 is published.

```
git clone --depth 1 -b immich_gadzoinks_v3 https://github.com/neal3000/immich_gadzoinks.git
cd immich_gadzoinks
./gz.sh install
```

It builds the server and sidecar, starts everything in order, then asks for an admin email and
password. It creates the account, enables tags and star ratings, makes an API key, gives it to
the sidecar and prints what to enter in ComfyUI's Gadzoinks settings.

- `--data DIR` chooses where photos and the database live (default `~/immich-gz-data`).
- `--port N` changes the port.
- `--gpu` runs machine learning on an NVIDIA GPU (needs the NVIDIA Container Toolkit).
- `--tagging` adds `ai/` tags to images automatically, `--no-tagging` leaves that off. Without
  either, the installer asks once. The setting is `GZ_TAG_ENABLED` in `docker/.env`.
- `--pull` uses images published by the `Gadzoinks images` workflow instead of building.

Later: `./gz.sh update`, `up`, `down`, `status`, `logs`. `./gz.sh dev` runs the hot-reload
development stack on the same port and data (needs [mise](https://mise.run)).

The `/gz/` read, search and ingest endpoints do not require a login. Keep port 2281 on a
trusted network or VPN.

---

## Manual development install
```
curl -fsSL https://get.docker.com | sh
sudo usermod -aG docker $USER
newgrp docker

sudo mkdir /opt/library
sudo chown $USER:$USER /opt/library/
git clone https://github.com/neal3000/immich_gadzoinks.git immich-dev
cd immich-dev
git checkout immich_gadzoinks

cp docker/example.env docker/.env
edit these values in .env , is DB_DATA_LOCATION used ?
# gazdoinks is the container name for custom code
GADZOINKS_URL=http://gadzoinks:2289
UPLOAD_LOCATION=/opt/library
DB_DATA_LOCATION=/opt/postgres
vi docker/.env

use mise to build
mise dev

cd docker/
docker compose -f docker-compose.dev.yml up immich-server immich-web database redis -d
docker compose -f docker-compose.dev.yml logs -f


test with web server http://localhost:3000
create account, create an API key ( and save it for later )
in account settings. Star Rating, Enable. Tags, enable.
click save

sudo apt install -y caddy
sudo tee /etc/caddy/Caddyfile << 'EOF'
:2281 {
    handle /gz/* {
        reverse_proxy localhost:2289
    }
    handle {
        reverse_proxy localhost:3000
    }
}
EOF

sudo systemctl restart caddy
sudo systemctl enable caddy

docker compose -f docker-compose.dev.yml up -d gadzoinks
cd ~/immich-dev
mise dev

test with web server http://localhost:2281
test with comfyui
install comfyui_gprompts ( you can use comfyui mananger (--enable-manager) , or install into custom_nodes folder )
open comfyui settings, select 'Gadzoinks' enter api key , hostname and port
use 'Save Image to Immich' node , instead of 'Save Image'
```
