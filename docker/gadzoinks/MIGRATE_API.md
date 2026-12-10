# Gadzoinks migration API

Endpoints in the gadzoinks sidecar (`gz_migrate.py`) for moving Gadzoinks
data between servers. Used by [gzsync](https://github.com/neal3000/gzsync),
but any client can use them.

The sidecar knows nothing about the other server. A client exports bundles
from the source keyed by source asset id, swaps in the destination's asset
ids (match by checksum through the Immich API), and imports them.

## Authentication

`/gz/migrate/export` and `/gz/migrate/import` require an Immich API key in
the `x-api-key` header. The sidecar checks it with Immich (`GET /api/users/me`,
cached for 5 minutes) and reads or writes only assets owned by that user.
Other ids are returned in `skipped`.

| Status | Meaning |
|---|---|
| 401 | Missing or invalid API key |
| 400 | Malformed body, or more than `max_batch` items |
| 502 | The sidecar could not reach Immich to check the key (check `IMMICH_URL`) |

## `GET /gz/migrate`

No auth. Capability check.

```json
{"version": 1, "max_batch": 500}
```

A 404 or a non-JSON response means the server has no sidecar, or `/gz` is
not routed to it at that URL.

## `POST /gz/migrate/export`

```json
{"asset_ids": ["<uuid>", "..."]}
```

Response: one bundle per asset that has any Gadzoinks data. Assets without
data are simply absent from `items`.

```json
{
  "version": 1,
  "items": {
    "<asset uuid>": {
      "metadata": {
        "prompt": "...", "negative_prompt": null, "model": "...",
        "seed": 123, "steps": 20, "cfg": 3.5, "sampler_name": "euler",
        "scheduler": "simple", "width": 1024, "height": 1024,
        "app": "ComfyUI", "source_host": "...", "meta_source": "gadzoinks",
        "created_at": "2026-12-01T10:00:00+00:00"
      },
      "architecture": {"name": "flux.2-klein", "vendor_name": "Black Forest Labs"},
      "loras": [
        {"filename": "x.safetensors", "name": "x", "strength": 0.8,
         "architecture": "sdxl", "architecture_vendor": "Stability AI"}
      ],
      "workflow": {"...": "ComfyUI UI-format graph"},
      "promptflow": {"...": "ComfyUI API-format graph"},
      "tagger": {
        "asset": {"tagger": "...", "model_version": "...", "inferred_at": "...", "mapped_vocab": "..."},
        "predictions": [{"label": "...", "confidence": 0.9, "category": "general"}],
        "applied": [{"path": "ai/...", "vocabulary_version": "...", "applied_at": "..."}]
      }
    }
  },
  "skipped": ["<uuid not owned by the caller>"]
}
```

`metadata` carries every `gz_asset_metadata` column except `asset_id` and
`architecture_id`. Architectures and LoRAs are carried by name and filename,
because their database ids differ between servers. Any part may be `null` or
empty.

## `POST /gz/migrate/import`

```json
{"items": [{"asset_id": "<destination uuid>", "bundle": {"...": "as exported"}}]}
```

The asset must already exist on this server and belong to the caller.
Unknown metadata keys are ignored (only columns that exist in this server's
schema are written), so bundles from older or newer sidecars import cleanly.

Response:

```json
{"metadata": 2, "metadata_kept": 1, "tagger": 1, "skipped": [], "errors": []}
```

| Field | Meaning |
|---|---|
| `metadata` | Metadata rows written |
| `metadata_kept` | Bundles whose metadata was not applied because this server already had node-written data |
| `tagger` | Tagger results imported |
| `skipped` | Asset ids not found or not owned by the caller |
| `errors` | Per-asset failures, `{"asset_id", "error"}`; other items still commit |

### Conflict rules

| Data | Rule |
|---|---|
| Metadata | Incoming wins, except that data written by the ComfyUI node (`meta_source = 'gadzoinks'`) is never replaced by data parsed from the file (`'embedded'`) |
| LoRAs, workflow, promptflow | Replaced together with the metadata row; left alone when the metadata row was kept |
| Tagger results | Kept if this server already inferred the asset; imported otherwise |

Each item is applied under the same per-asset advisory lock as `/gz/ingest`
and `/gz/ingest_embedded`, so an import racing an upload's embedded-metadata
ingest is safe.
