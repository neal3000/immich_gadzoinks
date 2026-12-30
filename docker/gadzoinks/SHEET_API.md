# Character sheets: `/gz/sheet/*`

Splits a character sheet that is already in Immich into front, back, left and right views,
and saves them to Immich as new images. For Meshy's multi-view, or anything else that wants
one picture per side.

You don't have to call this yourself: the GZViewer Mac app does it from *Split Character Sheet…*,
and *Load Character Views From Immich* in `comfyui_gprompts` loads the results into ComfyUI by id.

Pass an asset id, not an image. Send your own Immich API key in `x-api-key`; everything is
done with it, so results belong to you. A key without full access needs `asset.read`,
`asset.download`, `asset.upload`, `asset.delete` (only to bring a view back from the trash),
`tag.read`, `tag.create`, `tag.asset`, `album.read`, `album.create` and `albumAsset.create`.

## Ids, names and tags

For `sheetB_6296_00001_.png` the id is `6296`:

| view | file | tag |
|---|---|---|
| front | `sheetB_6296_front.png` | `front_6296` |
| back | `sheetB_6296_back.png` | `back_6296` |
| left | `sheetB_6296_left.png` | `left_6296` |
| right | `sheetB_6296_right.png` | `right_6296` |

All of them, and the sheet itself, are also tagged `character_6296`. The sheet alone is tagged `sheet_6296`.

The id is, in this order:

1. `id` in the request, such as `Jane` (`sheetB_Jane_front.png`, `front_Jane`). Letters,
   digits, `-` and `_`; spaces become `-`.
2. The last number of three or more digits in the file name. ComfyUI's counter (`_00001_`)
   doesn't count, because it isn't unique.
3. Eight characters made from the asset id, the same every time for the same sheet.

Left and right are the character's own.

## Find the figures

```
POST /gz/sheet/detect   {"asset_id": "…", "id": "Jane"}
```

Takes a second or so and changes nothing. Returns the numbered `figures` with their boxes
(`[x, y, width, height]` in pixels), the suggested `views`, the `id` and where it came from
(`given`, `filename` or `generated`), `warnings`, and `existing`: images already tagged with
this id, by view.

## Make the views

```
POST /gz/sheet/split
{
  "asset_id": "…",
  "id": "Jane",
  "views": {
    "front": {"figure": 1},
    "back":  {"figure": 6},
    "right": {"figure": 4},
    "left":  {"figure": 4, "mirrored": true}
  }
}
```

Only `asset_id` is required. Without `views` it uses what `detect` suggests. A view can have
a `"box": [x, y, w, h]` instead of a figure number.

| option | default | |
|---|---|---|
| `background` | `gray` | or `white`, `transparent` |
| `size` | the sheet's own scale | width and height, 256 to 4096 |
| `mirror` | `true` | without `views`: flip a side view to make a missing one, unless the character isn't symmetrical |
| `album` | `Character Views` | `null` for none |
| `replace` | `false` | see below |

If there are already views with this id, the answer is **409**. With `"replace": true` the
tags move to the new images, so `front_Jane` always finds exactly one. The old images stay, without their view and `character_` tags.
Anything you gave the `character_` tag yourself keeps it. If the id belonged to another sheet, its `sheet_` tag moves too.

The answer is **202** with a `job_id`:

```
GET /gz/sheet/jobs/{job_id}
```

`status` is `queued`, `running`, `done` or `failed`; `progress` goes from 0 to 1; `views`
lists the new assets. Jobs run one at a time and are forgotten when the sidecar restarts.

## Running it

CPU only, on half the cores (`GZ_SHEET_THREADS` to change that). About a minute per sheet on
two cores. The first one downloads a 170 MB model to the `/models` volume. It is unloaded
after two idle minutes.

It expects a plain backdrop. Front and back are told apart by the face's skin colour, so
masked or non-human characters may need `views` set by hand.

Tests: `python tests/test_sheet.py`, with `--model` to include the real background removal.
