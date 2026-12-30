"""/gz/sheet/*: split a character sheet that is in Immich. See SHEET_API.md.

Everything is done with the caller's own Immich API key, passed on from the request, so
this can't reach or change anything the caller couldn't.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import queue
import threading
import traceback
import uuid
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Literal

import requests as req
from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field, field_validator

import gz_sheet

router = APIRouter(prefix="/gz/sheet")

DEFAULT_ALBUM = "Character Views"
KEEP_JOBS = 100
MAX_WAITING = 20


def log(message):
    print(message, flush=True)


# ---------------------------------------------------------------------------
# Immich
# ---------------------------------------------------------------------------


class ImmichError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class Immich:
    def __init__(self, key: str):
        self.base = os.environ.get("IMMICH_URL", "http://localhost:2281").rstrip("/") + "/api"
        self.session = req.Session()
        self.session.headers.update({"x-api-key": key, "Accept": "application/json"})

    def call(self, method, path, timeout=60, **kw):
        try:
            r = self.session.request(method, self.base + path, timeout=timeout, **kw)
        except req.RequestException as e:
            raise ImmichError(502, f"can't reach Immich: {type(e).__name__}") from e
        if not r.ok:
            try:
                message = r.json().get("message")
            except (ValueError, AttributeError):
                message = None
            if isinstance(message, list):
                message = ", ".join(str(m) for m in message)
            status = r.status_code if r.status_code in (400, 401, 403, 404) else 502
            raise ImmichError(status, f"Immich: {message or r.reason} ({method} {path.split('?')[0]})")
        return r

    def asset(self, asset_id):
        return self.call("GET", f"/assets/{asset_id}").json()

    def original(self, asset_id) -> bytes:
        return self.call("GET", f"/assets/{asset_id}/original", timeout=300, headers={"Accept": "*/*"}).content

    def tag_ids(self) -> dict[str, str]:
        return {t["value"]: t["id"] for t in self.call("GET", "/tags").json()}

    def tagged(self, tag_id) -> set[str]:
        found, page = set(), 1
        while page:
            assets = self.call("POST", "/search/metadata", json={"tagIds": [tag_id], "page": page, "size": 1000}).json()["assets"]
            found |= {a["id"] for a in assets["items"]}
            page = int(assets["nextPage"]) if assets.get("nextPage") else None
        return found

    def upload(self, name: str, png: bytes, when: str) -> str:
        r = self.call("POST", "/assets", timeout=300, files={"assetData": (name, png, "image/png")}, data={
            "deviceAssetId": f"gz-sheet-{hashlib.sha1(png).hexdigest()}", "deviceId": "gadzoinks",
            "fileCreatedAt": when, "fileModifiedAt": when,
        }).json()
        if r.get("status") == "duplicate":
            # The very same picture was made before. If it's in the trash, bring it back.
            if self.asset(r["id"]).get("isTrashed"):
                self.call("POST", "/trash/restore/assets", json={"ids": [r["id"]]})
        return r["id"]

    def tag(self, value: str, asset_ids: list[str]) -> str:
        made = self.call("PUT", "/tags", json={"tags": [value]}).json()
        tag = next((t for t in made if t["value"] == value), made[-1])
        self.call("PUT", f"/tags/{tag['id']}/assets", json={"ids": asset_ids})
        return tag["id"]

    def untag(self, tag_id: str, asset_ids: list[str]):
        self.call("DELETE", f"/tags/{tag_id}/assets", json={"ids": asset_ids})

    def add_to_album(self, name: str, asset_ids: list[str]) -> str:
        albums = self.call("GET", "/albums").json()
        album = next((a for a in albums if a["albumName"].lower() == name.lower()), None)
        if album is None:
            return self.call("POST", "/albums", json={"albumName": name, "assetIds": asset_ids}).json()["id"]
        self.call("PUT", f"/albums/{album['id']}/assets", json={"ids": asset_ids})
        return album["id"]


# ---------------------------------------------------------------------------
# Requests
# ---------------------------------------------------------------------------


class SheetRequest(BaseModel):
    asset_id: uuid.UUID
    # "Jane". Without it, the number in the file name, or else one made from the asset.
    id: str | None = None

    @field_validator("id")
    @classmethod
    def _clean(cls, value):
        return gz_sheet.clean_id(value) if value and value.strip() else None


class ViewRequest(BaseModel):
    """Which figure a view is: its number from /detect, or a box drawn by the user."""
    figure: int | None = None
    box: tuple[float, float, float, float] | None = None  # x, y, width, height in pixels
    mirrored: bool = False


class SplitRequest(SheetRequest):
    # Left out: the ones /detect would pick.
    views: dict[Literal["front", "back", "left", "right"], ViewRequest] | None = None
    mirror: bool = True
    background: Literal["gray", "white", "transparent"] = "gray"
    size: int | None = Field(None, ge=256, le=4096)
    album: str | None = DEFAULT_ALBUM
    # Views with this id exist already: move their tags to the new ones.
    replace: bool = False


def _client(key: str | None) -> Immich:
    if not key:
        raise HTTPException(401, "send your Immich API key in x-api-key")
    return Immich(key)


def _identify(asset: dict, wanted: str | None) -> tuple[str, str, str]:
    prefix, found = gz_sheet.split_name(asset["originalFileName"])
    if wanted:
        return prefix, wanted, "given"
    if found:
        return prefix, found, "filename"
    return prefix, gz_sheet.generated_id(asset["id"]), "generated"


def _tag_name(view: str, sheet_id: str) -> str:
    return f"{view}_{sheet_id}"


def _load(immich: Immich, asset_id: str):
    asset = immich.asset(asset_id)
    if asset.get("type") != "IMAGE":
        raise ImmichError(400, "a character sheet has to be an image")
    return asset


def _existing(immich: Immich, sheet_id: str) -> dict[str, set[str]]:
    """Images that already have this id's tags, by view."""
    tags = immich.tag_ids()
    found = {}
    for view in gz_sheet.VIEWS:
        tag_id = tags.get(_tag_name(view, sheet_id))
        ids = immich.tagged(tag_id) if tag_id else set()
        if ids:
            found[view] = ids
    return found


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.post("/detect")
def detect(body: SheetRequest, x_api_key: str | None = Header(None)):
    """Finds the figures and suggests the views. Quick; changes nothing."""
    immich = _client(x_api_key)
    try:
        asset = _load(immich, str(body.asset_id))
        img = gz_sheet.decode(immich.original(asset["id"]))
        prefix, sheet_id, source = _identify(asset, body.id)
        existing = _existing(immich, sheet_id)
    except ImmichError as e:
        raise HTTPException(e.status, str(e)) from e
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    figures = gz_sheet.find_figures(img)
    views, warnings = gz_sheet.choose_views(figures) if figures else ({}, ["No full-body figures were found."])
    return {
        "asset_id": asset["id"], "file_name": asset["originalFileName"],
        "width": img.shape[1], "height": img.shape[0],
        "prefix": prefix, "id": sheet_id, "id_source": source,
        "figures": [{"figure": f.index, "box": f.box, "kind": f.kind, "facing": f.facing or None} for f in figures],
        "views": {name: {"figure": v.figure.index, "mirrored": v.mirrored} for name, v in views.items()},
        "existing": {view: sorted(ids) for view, ids in existing.items()},
        "warnings": warnings,
    }


@router.post("/split", status_code=202)
def split(body: SplitRequest, x_api_key: str | None = Header(None)):
    """Cuts the views out and saves them to Immich. Returns a job to ask about."""
    immich = _client(x_api_key)
    if body.views is not None:
        if not body.views:
            raise HTTPException(422, "no views given")
        for name, v in body.views.items():
            if (v.figure is None) == (v.box is None):
                raise HTTPException(422, f"{name}: give either a figure or a box")
    try:
        asset = _load(immich, str(body.asset_id))
        prefix, sheet_id, _ = _identify(asset, body.id)
        existing = _existing(immich, sheet_id)
    except ImmichError as e:
        raise HTTPException(e.status, str(e)) from e
    if existing and not body.replace:
        raise HTTPException(409, f"there are already views with the id {sheet_id}. "
                                 "Use another id, or replace to move the tags to the new ones.")
    job = Job(body, immich, asset, prefix, sheet_id, _fingerprint(x_api_key))
    _enqueue(job)
    return job.public()


@router.get("/jobs/{job_id}")
def job_status(job_id: uuid.UUID, x_api_key: str | None = Header(None)):
    with _jobs_lock:
        job = _jobs.get(str(job_id))
    if job is None or not x_api_key or not hmac.compare_digest(job.owner, _fingerprint(x_api_key)):
        raise HTTPException(404, "no such job. They are forgotten when the sidecar restarts.")
    return job.public()


# ---------------------------------------------------------------------------
# Jobs: one at a time, in a thread, so the API stays responsive
# ---------------------------------------------------------------------------


def _fingerprint(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


class Job:
    def __init__(self, body, immich, asset, prefix, sheet_id, owner):
        self.job_id = str(uuid.uuid4())
        self.body, self.immich, self.asset = body, immich, asset
        self.prefix, self.sheet_id, self.owner = prefix, sheet_id, owner
        self.status = "queued"
        self.progress = 0.0
        self.views: list[dict] = []
        self.warnings: list[str] = []
        self.error: str | None = None

    def public(self):
        return {
            "job_id": self.job_id, "status": self.status, "progress": round(self.progress, 2),
            "asset_id": self.asset["id"], "id": self.sheet_id,
            "views": self.views, "warnings": self.warnings, "error": self.error,
        }

    def run(self):
        body, immich = self.body, self.immich
        img = gz_sheet.decode(immich.original(self.asset["id"]))
        figures = gz_sheet.find_figures(img)
        if body.views is None:
            if not figures:
                raise ValueError("no full-body figures were found")
            views, self.warnings = gz_sheet.choose_views(figures, body.mirror)
        else:
            views = {}
            for name in gz_sheet.VIEWS:
                v = body.views.get(name)
                if v is None:
                    continue
                if v.box is not None:
                    figure = gz_sheet.figure_from_box(img, v.box, figures)
                else:
                    figure = next((f for f in figures if f.index == v.figure), None)
                    if figure is None:
                        raise ValueError(f"{name}: there is no figure {v.figure}")
                views[name] = gz_sheet.View(figure, v.mirrored)

        steps = gz_sheet.distinct_figures(views) * gz_sheet.Matte.PASSES
        done = 0

        def step():
            nonlocal done
            done += 1
            self.progress = 0.9 * done / steps

        pictures = gz_sheet.render(img, views, gz_sheet.get_matte(log), body.background, body.size, step)

        # Next to the sheet in the timeline, wherever that is.
        when = self.asset.get("fileCreatedAt") or datetime.now(timezone.utc).isoformat()
        replaced = set()
        for name, picture in pictures.items():
            file_name = f"{self.prefix}_{self.sheet_id}_{name}.png"
            new_id = immich.upload(file_name, gz_sheet.encode(picture), when)
            tag = _tag_name(name, self.sheet_id)
            tag_id = immich.tag(tag, [new_id])
            if body.replace:
                # So a tag always finds exactly one image. The old ones stay, untagged.
                old = immich.tagged(tag_id) - {new_id}
                if old:
                    immich.untag(tag_id, sorted(old))
                    replaced |= old
            self.views.append({"view": name, "asset_id": new_id, "file_name": file_name, "tag": tag,
                               "mirrored": views[name].mirrored})
        if body.replace:
            # A view the new set doesn't have mustn't keep pointing at the old character.
            for name, ids in _existing(immich, self.sheet_id).items():
                if name not in pictures:
                    immich.untag(immich.tag_ids()[_tag_name(name, self.sheet_id)], sorted(ids))
                    replaced |= ids
        # One tag that finds the whole set: the views and the sheet they came from.
        everything = [v["asset_id"] for v in self.views] + [self.asset["id"]]
        tag_id = immich.tag(_tag_name("character", self.sheet_id), everything)
        # Only views that were replaced. Anything else with this tag was added by hand.
        replaced -= set(everything)
        if replaced:
            immich.untag(tag_id, sorted(replaced))
        # And one that finds just the sheet. If another sheet had this id, it moves here.
        tag_id = immich.tag(_tag_name("sheet", self.sheet_id), [self.asset["id"]])
        old = immich.tagged(tag_id) - {self.asset["id"]}
        if body.replace and old:
            immich.untag(tag_id, sorted(old))
        if body.album:
            immich.add_to_album(body.album, [v["asset_id"] for v in self.views])
        self.progress = 1.0


_jobs: OrderedDict[str, Job] = OrderedDict()
_jobs_lock = threading.Lock()
_queue: queue.Queue[Job] = queue.Queue()
_worker: threading.Thread | None = None


def _enqueue(job: Job):
    global _worker
    with _jobs_lock:
        if _queue.qsize() >= MAX_WAITING:
            raise HTTPException(429, "too many sheets are waiting. Try again in a few minutes.")
        _jobs[job.job_id] = job
        for old in [k for k, j in _jobs.items() if j.status in ("done", "failed")][:max(0, len(_jobs) - KEEP_JOBS)]:
            del _jobs[old]
        _queue.put(job)
        if _worker is None or not _worker.is_alive():
            _worker = threading.Thread(target=_work, name="gz-sheet", daemon=True)
            _worker.start()


def _work():
    while True:
        try:
            job = _queue.get(timeout=120)
        except queue.Empty:
            gz_sheet.release_matte()
            job = _queue.get()
        job.status = "running"
        try:
            job.run()
            job.status = "done"
            log(f"sheet: {job.sheet_id}: saved {', '.join(v['view'] for v in job.views)}")
        except (ImmichError, ValueError) as e:
            job.error, job.status = str(e), "failed"
            log(f"sheet: {job.sheet_id}: {e}")
        except Exception:
            job.error, job.status = "something went wrong. The sidecar's log has the details.", "failed"
            log("sheet: " + traceback.format_exc())
        finally:
            job.immich.session.close()
