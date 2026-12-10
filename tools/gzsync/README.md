# gzsync

One-way, duplicate-aware migration from one Immich server to another. Think
rsync for Immich: run it as often as you like. Anything already on the
destination is skipped, everything else is copied, and nothing on the source
is ever changed or deleted.

It works with any Immich server. If both servers also run the Gadzoinks
sidecar, the AI generation data travels too. Everything goes through HTTP APIs
with ordinary Immich API keys; no database access is needed.

## What it copies

- Original files, checksum-verified, with capture/modified dates, filename,
  favorite and archive state
- Live photos (the hidden motion video is copied and re-linked)
- Description and star rating
- Tags, by full path
- Albums you own (matched by name on the destination, created if missing)
- With the Gadzoinks sidecar on both ends: prompts and generation settings,
  LoRAs, ComfyUI workflows, and the auto-tagger's results (so the destination
  does not re-run tag inference)

Not copied: faces/people, stacks, shared-album membership, partner sharing,
the locked folder, the trash, and non-destructive edits.

## Duplicates

Detected the way Immich does it, by SHA1 checksum per user. A file already on
the destination is not uploaded again, but its tags, albums and favorite flag
are merged onto the existing copy. A description or rating is only filled in
where the destination has none.

Gadzoinks data on the destination follows the sidecar's import rules: data
written by the ComfyUI node is never replaced by data parsed from the file,
and a destination's own tagger results are kept.

## Install

```
python3 -m venv ~/gzsync-venv
~/gzsync-venv/bin/pip install requests requests-toolbelt
```

## Use

Create an API key for the same user on both servers ("All permissions" is
simplest). Keys can be passed as flags or environment variables:

```
export GZSYNC_SRC_KEY=source-api-key
export GZSYNC_DST_KEY=destination-api-key
```

Dry run first, then a single album, then everything:

```
~/gzsync-venv/bin/python gzsync.py --src http://old.example:2281 --dst http://new.example:2281 --dry-run
~/gzsync-venv/bin/python gzsync.py --src http://old.example:2281 --dst http://new.example:2281 --album "Some album"
~/gzsync-venv/bin/python gzsync.py --src http://old.example:2281 --dst http://new.example:2281 --jobs 4
```

Run once per Immich user. Interrupted runs are safe to repeat.

| Option | Meaning |
|---|---|
| `--src`, `--dst` | Server URLs |
| `--src-gz`, `--dst-gz` | URL that serves `/gz`, if different from the server URL |
| `--jobs N` | Parallel file transfers (default 4) |
| `--album NAME` | Only assets in this source album (repeatable) |
| `--taken-after YYYY-MM-DD` | Only assets taken on or after this date |
| `--no-tags`, `--no-albums`, `--no-meta`, `--no-gz` | Skip that part |
| `--tmp DIR` | Folder for files in flight (default: system temp) |
| `--dry-run` | Report what would happen, write nothing |

With the standard Gadzoinks Caddy setup, port 2281 serves both Immich and
`/gz`, so `--src`/`--dst` alone are enough. If you point at Immich's own port
(2283), add `--src-gz`/`--dst-gz` with the Caddy or sidecar URL.

Tip: set `GZ_TAG_ENABLED=0` on the destination sidecar while migrating, so its
tagger does not start on new uploads before their tag results arrive.

## Sidecar endpoints used

Provided by `docker/gadzoinks/gz_migrate.py`. All require `x-api-key`; the key
is checked against Immich and only the caller's own assets are read or written.

| Endpoint | Purpose |
|---|---|
| `GET /gz/migrate` | Capability check, version, max batch size |
| `POST /gz/migrate/export` | `{"asset_ids": [...]}` returns a bundle per asset |
| `POST /gz/migrate/import` | `{"items": [{"asset_id", "bundle"}]}` applies bundles |
