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

The `comfyui_gprompts` node pack contains a few helpful nodes along with ones that save to an Immich server and load images back from it. gprompts is a powerful prompt expansion tool, and string formatter let you build strings from multiple sources and system variables (date, hostname,OS name...)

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
| Automatic `ai/` tags (optional) | ✗ | ✓ |
| Split character sheets into views | ✗ | ✓ |

---

## Asset Viewer — Metadata Panel

![Immich asset viewer showing Gadzoinks AI Generation metadata panel](images/image1.png)

---

## Search — AI Generation Filters

Immich search extended with AI Generation fields: prompt text, architecture, model, and LoRA.

![Immich search dialog showing AI Generation filter fields](images/search.png)

---

## Automatic tagging

Off by default. When it's on, the sidecar tags images by what they show, under `ai/`, on the CPU.
`./gz.sh install` asks about it once. To turn it on later, set `GZ_TAG_ENABLED=1` in `docker/.env`
and run `./gz.sh up`. The first pass over a large library takes hours.

`GZ_TAG_PROMPT_BOOST` (default 0, try 0.17) also adds a tag the model is less sure of, if the image's
prompt names it. This and the other settings are in
[docker/gadzoinks/README-tagger.md](docker/gadzoinks/README-tagger.md).

---

## Character sheets

Splits a character sheet that is already in Immich into front, back, left and right views on a plain
background, and saves them as new images in the *Character Views* album. For Meshy's multi-view, or
anything else that wants one picture per side. For `sheetB_6315_00001_.png`:

| image | tags |
|---|---|
| each view, such as `sheetB_6315_front.png` | `front_6315` (or `back_`, `left_`, `right_`) and `character_6315` |
| the sheet | `sheet_6315` and `character_6315` |

The ID comes from the file name, or you choose one, such as `Jane`. A missing side view is made by
flipping the other one, unless the character isn't symmetrical, such as with a braid over one shoulder.

- **From the GZViewer Mac app**: right-click a sheet, *Split Character Sheet…*
- **From ComfyUI**: *Load Character Views From Immich* in `comfyui_gprompts` loads the views by ID.
- **From a script**: see [docker/gadzoinks/SHEET_API.md](docker/gadzoinks/SHEET_API.md).

It runs on the CPU, about a minute per sheet, so the GPU stays free for ComfyUI.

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
│  everything else  ────────► Immich                  │
└───────┬───────────────────────────────┬─────────────┘
        │ /gz REST calls                │ standard Immich API
        ▼                               ▼
┌───────────────────┐        ┌──────────────────────┐
│  Gadzoinks server │        │  Immich              │
│  (Docker)         │        │  (Docker, patched)   │
│  FastAPI          │        └──────────────────────┘
│  metadata, search │
│  tags, sheets     │
└───────┬───────────┘
        │ SQL write
        ▼
┌─────────────────────────────────────────────────────┐
│  Postgres                                           │
│  asset (Immich)  ·  gz_* tables                     │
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

### gz.sh
- Installs, updates, starts and stops the whole stack. See *Quick install*

### docker/docker-compose.gadzoinks.yml
- The stack: Immich with the patched server and web app, the Gadzoinks sidecar, machine learning,
  Postgres, Redis (Valkey) and Caddy. The sidecar shares Immich's Postgres

### docker/gadzoinks.Caddyfile
- `/gz/*` goes to the sidecar, everything else to Immich

### docker/gadzoinks
- `main.py`: the FastAPI app. Receives and stores generation metadata, serves it to the viewer
  (`GET /gz/assets/{id}/meta` and `/workflow`), searches it (`POST /gz/search`), and creates its
  tables: `gz_asset_metadata`, linked to Immich's `asset` by ID, and others for architectures, LoRAs
  and workflows
- `gz_tagger.py`: automatic tagging
- `gz_sheet.py`, `gz_sheet_api.py`: splitting character sheets
- `gz_migrate.py`: moving data between servers

### server/src/services/gadzoinks.service.ts
- Sends the generation metadata embedded in any imported file to the sidecar, so images from ComfyUI,
  A1111, Forge, NovelAI and others are read however they were uploaded

### web/src/lib/components/asset-viewer/DetailPanelGadzoinks.svelte
- The AI Generation panel in the asset viewer, with the *Download workflow* button. Only shown when an
  image has metadata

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
trusted network or VPN. Splitting character sheets does need an Immich API key.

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
