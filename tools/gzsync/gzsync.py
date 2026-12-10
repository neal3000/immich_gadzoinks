#!/usr/bin/env python3
"""
gzsync - one-way, duplicate-aware migration from one Immich server to
another. Think "rsync for Immich": run it as often as you like; anything
already on the destination is skipped, everything else is copied.

Works with any Immich server. If both servers also run the Gadzoinks
sidecar, the AI generation data travels too. Everything goes through HTTP
APIs with ordinary Immich API keys; no database access is needed.

What it copies (source -> destination, never the other way, never deletes):
  * original files (checksum-verified), keeping capture/modified dates,
    filename, favorite and archive state
  * live photos (the hidden motion video is copied and re-linked)
  * description and star rating
  * tags (full paths, e.g. people/family or ai/lora/some-lora)
  * albums you own (matched by name on the destination, created if missing)
  * with the Gadzoinks sidecar on both ends: prompts and generation
    settings, LoRAs, ComfyUI workflows, and the auto-tagger's results

What it does not copy: faces/people, stacks, shared-album membership,
partner sharing, the locked folder, the trash, and non-destructive edits.

Duplicates are detected the way Immich does it, by SHA1 checksum per user.
A file that is already on the destination is not uploaded again, but its
tags, albums, favorite flag and Gadzoinks data are still merged onto the
existing copy.

Run once per Immich user (API keys are per user).

Setup:
  python3 -m venv ~/gzsync-venv
  ~/gzsync-venv/bin/pip install requests requests-toolbelt

API keys can be flags or environment variables GZSYNC_SRC_KEY and
GZSYNC_DST_KEY. The key needs (at least): asset.read, asset.download,
asset.upload, asset.update, album.read, album.create, albumAsset.create,
tag.read, tag.create, tag.asset, user.read. "All permissions" is simplest.

The Gadzoinks endpoints live under /gz on whatever URL routes them (with the
standard Caddy setup, the same URL as Immich on port 2281). If Immich itself
is on a different URL, pass --src-gz / --dst-gz.

Example:
  gzsync.py --src http://old.example:2281 --dst http://new.example:2281 --dry-run
  gzsync.py --src http://old.example:2281 --dst http://new.example:2281 --jobs 4
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import logging
import os
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Any, Iterable, Iterator

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

try:
    from requests_toolbelt.multipart.encoder import MultipartEncoder
except ImportError:
    MultipartEncoder = None

log = logging.getLogger("gzsync")

VISIBLE = ["timeline", "archive"]
CHUNK = 1000


def chunks(seq: list, n: int = CHUNK) -> Iterator[list]:
    for i in range(0, len(seq), n):
        yield seq[i : i + n]


class ImmichError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# Immich API
# ---------------------------------------------------------------------------


class Immich:
    def __init__(self, url: str, key: str, label: str, jobs: int):
        self.url = url.rstrip("/")
        if self.url.endswith("/api"):
            self.url = self.url[:-4]
        self.label = label
        self.s = requests.Session()
        self.s.headers.update({"x-api-key": key, "Accept": "application/json"})
        retry = Retry(
            total=4,
            backoff_factor=1.5,
            status_forcelist=(502, 503, 504),
            allowed_methods=frozenset(["GET"]),
        )
        adapter = HTTPAdapter(
            pool_connections=jobs + 4, pool_maxsize=jobs + 4, max_retries=retry
        )
        self.s.mount("http://", adapter)
        self.s.mount("https://", adapter)
        self._new_search: bool | None = None

    def req(self, method: str, path: str, timeout=(30, 300), **kw) -> requests.Response:
        r = self.s.request(method, f"{self.url}/api{path}", timeout=timeout, **kw)
        if not r.ok:
            raise ImmichError(
                f"{self.label} {method} {path}: HTTP {r.status_code} {r.text[:300]}"
            )
        return r

    def json(self, method: str, path: str, **kw) -> Any:
        r = self.req(method, path, **kw)
        return r.json() if r.content else None

    def me(self) -> dict:
        return self.json("GET", "/users/me")

    # Search. Newer servers (v3.2+) take a structured filter and a cursor;
    # older ones take flat fields and a page number. Try the new shape first.

    def search(
        self,
        *,
        album_id: str | None = None,
        tag_id: str | None = None,
        with_exif: bool = False,
    ) -> Iterator[dict]:
        if self._new_search is not False:
            try:
                yield from self._search_new(album_id, tag_id, with_exif)
                self._new_search = True
                return
            except ImmichError as e:
                if self._new_search or "HTTP 400" not in str(e):
                    raise
                log.debug("%s: structured search rejected, using flat search", self.label)
                self._new_search = False
        for vis in VISIBLE:
            yield from self._search_flat(vis, album_id, tag_id, with_exif)

    def _search_new(self, album_id, tag_id, with_exif) -> Iterator[dict]:
        flt: dict[str, Any] = {"visibility": {"in": VISIBLE}}
        if album_id:
            flt["albumIds"] = {"any": [album_id]}
        if tag_id:
            flt["tagIds"] = {"any": [tag_id]}
        cursor = None
        while True:
            body: dict[str, Any] = {"filter": flt, "size": CHUNK}
            if with_exif:
                body["withExif"] = True
            if cursor:
                body["cursor"] = cursor
            res = self.json("POST", "/search/metadata", json=body)["assets"]
            yield from res["items"]
            cursor = res.get("nextCursor")
            if not cursor or not res["items"]:
                return

    def _search_flat(self, vis, album_id, tag_id, with_exif) -> Iterator[dict]:
        page = 1
        while True:
            body: dict[str, Any] = {"visibility": vis, "size": CHUNK, "page": page}
            if with_exif:
                body["withExif"] = True
            if album_id:
                body["albumIds"] = [album_id]
            if tag_id:
                body["tagIds"] = [tag_id]
            res = self.json("POST", "/search/metadata", json=body)["assets"]
            yield from res["items"]
            if not res.get("nextPage") or not res["items"]:
                return
            page = int(res["nextPage"])

    def asset(self, asset_id: str) -> dict:
        return self.json("GET", f"/assets/{asset_id}")


# ---------------------------------------------------------------------------
# Plan
# ---------------------------------------------------------------------------


@dataclass
class Stats:
    lock: threading.Lock = field(default_factory=threading.Lock)
    uploaded: int = 0
    duplicates: int = 0
    trashed_on_dst: int = 0
    unsupported: int = 0
    failed: int = 0
    bytes: int = 0
    errors: list[str] = field(default_factory=list)

    def add(self, **kw):
        with self.lock:
            for k, v in kw.items():
                setattr(self, k, getattr(self, k) + v)

    def error(self, msg: str):
        with self.lock:
            self.failed += 1
            self.errors.append(msg)
        log.error(msg)


def b64_to_bytes(checksum: str) -> bytes:
    if len(checksum) == 40:
        return bytes.fromhex(checksum)
    return base64.b64decode(checksum)


class Migrator:
    def __init__(self, args):
        self.args = args
        self.src = Immich(args.src, args.src_key, "source", args.jobs)
        self.dst = Immich(args.dst, args.dst_key, "destination", args.jobs)
        self.stats = Stats()
        self.idmap: dict[str, str] = {}
        self.new_ids: set[str] = set()
        self.map_lock = threading.Lock()
        self.tmpdir = args.tmp or tempfile.gettempdir()

    # -- discovery --------------------------------------------------------

    def collect(self):
        a = self.args
        log.info("source: listing assets")
        assets = {x["id"]: x for x in self.src.search(with_exif=True)}
        log.info("source: %d assets (timeline + archive)", len(assets))

        if a.album:
            wanted = set(a.album)
            keep: set[str] = set()
            for alb in self.src_albums():
                if alb["albumName"] in wanted:
                    keep |= {x["id"] for x in self.src.search(album_id=alb["id"])}
                    wanted.discard(alb["albumName"])
            if wanted:
                log.warning("source albums not found: %s", ", ".join(sorted(wanted)))
            assets = {k: v for k, v in assets.items() if k in keep}
            log.info("limited to %d assets in the selected albums", len(assets))

        if a.taken_after:
            assets = {
                k: v
                for k, v in assets.items()
                if (v.get("localDateTime") or v.get("fileCreatedAt") or "") >= a.taken_after
            }
            log.info("limited to %d assets taken on/after %s", len(assets), a.taken_after)

        self.assets = assets

    def src_albums(self) -> list[dict]:
        if not hasattr(self, "_src_albums"):
            mine = self.src_me["id"]
            self._src_albums = [
                x for x in self.src.json("GET", "/albums") if x.get("ownerId", mine) == mine
            ]
        return self._src_albums

    # -- duplicate check --------------------------------------------------

    def check(self) -> list[dict]:
        todo = []
        items = list(self.assets.values())
        for part in chunks(items):
            res = self.dst.json(
                "POST",
                "/assets/bulk-upload-check",
                json={"assets": [{"id": x["id"], "checksum": x["checksum"]} for x in part]},
            )["results"]
            for r in res:
                sid = r["id"]
                if r["action"] == "accept":
                    todo.append(self.assets[sid])
                elif r.get("reason") == "duplicate":
                    if r.get("isTrashed"):
                        self.stats.add(trashed_on_dst=1)
                        log.warning(
                            "%s is in the destination's trash; restore it there to merge metadata",
                            self.assets[sid].get("originalFileName"),
                        )
                        continue
                    self.idmap[sid] = r["assetId"]
                    self.stats.add(duplicates=1)
                else:
                    self.stats.add(unsupported=1)
                    log.warning(
                        "destination rejects %s: %s",
                        self.assets[sid].get("originalFileName"),
                        r.get("reason"),
                    )
        return todo

    # -- transfer ---------------------------------------------------------

    def download(self, asset: dict) -> str:
        want = b64_to_bytes(asset["checksum"])
        fd, path = tempfile.mkstemp(prefix="gzsync-", dir=self.tmpdir)
        sha = hashlib.sha1()
        size = 0
        try:
            with os.fdopen(fd, "wb") as f, self.src.s.get(
                f"{self.src.url}/api/assets/{asset['id']}/original",
                stream=True,
                timeout=(30, 600),
            ) as r:
                if not r.ok:
                    raise ImmichError(f"source download {asset['id']}: HTTP {r.status_code}")
                for block in r.iter_content(1 << 20):
                    f.write(block)
                    sha.update(block)
                    size += len(block)
            if sha.digest() != want:
                raise ImmichError(
                    f"checksum mismatch downloading {asset.get('originalFileName')} ({asset['id']})"
                )
        except BaseException:
            os.unlink(path)
            raise
        self.stats.add(bytes=size)
        return path

    def upload(self, asset: dict, path: str, visibility: str, live_id: str | None) -> dict:
        fields: dict[str, Any] = {
            "fileCreatedAt": asset["fileCreatedAt"],
            "fileModifiedAt": asset.get("fileModifiedAt") or asset["fileCreatedAt"],
            "filename": asset.get("originalFileName") or os.path.basename(path),
            "isFavorite": "true" if asset.get("isFavorite") else "false",
            "visibility": visibility,
        }
        if live_id:
            fields["livePhotoVideoId"] = live_id
        headers = {"x-immich-checksum": asset["checksum"]}
        name = fields["filename"]
        with open(path, "rb") as fh:
            if MultipartEncoder is not None:
                enc = MultipartEncoder(
                    fields={**fields, "assetData": (name, fh, "application/octet-stream")}
                )
                headers["Content-Type"] = enc.content_type
                return self.dst.json(
                    "POST", "/assets", data=enc, headers=headers, timeout=(30, 3600)
                )
            return self.dst.json(
                "POST",
                "/assets",
                data=fields,
                files={"assetData": (name, fh, "application/octet-stream")},
                headers=headers,
                timeout=(30, 3600),
            )

    def copy_file(self, asset: dict, visibility: str, live_id: str | None = None) -> dict:
        last = None
        for attempt in range(3):
            path = None
            try:
                path = self.download(asset)
                return self.upload(asset, path, visibility, live_id)
            except (ImmichError, requests.RequestException) as e:
                last = e
                if "checksum mismatch" in str(e) or "HTTP 4" in str(e):
                    break
                time.sleep(3 * (attempt + 1))
            finally:
                if path and os.path.exists(path):
                    os.unlink(path)
        raise last

    def transfer(self, asset: dict):
        name = asset.get("originalFileName") or asset["id"]
        try:
            live_dst = None
            if asset.get("livePhotoVideoId"):
                try:
                    motion = self.src.asset(asset["livePhotoVideoId"])
                    live_dst = self.copy_file(motion, "hidden")["id"]
                except Exception as e:
                    log.warning("%s: motion part not copied (%s); copying the still only", name, e)
            res = self.copy_file(asset, asset.get("visibility", "timeline"), live_dst)
            with self.map_lock:
                self.idmap[asset["id"]] = res["id"]
                if res["status"] == "created":
                    self.new_ids.add(asset["id"])
            if res["status"] == "created":
                self.stats.add(uploaded=1)
            else:
                self.stats.add(duplicates=1)
            log.debug("%s -> %s (%s)", name, res["id"], res["status"])
        except Exception as e:
            self.stats.error(f"{name} ({asset['id']}): {e}")

    def transfer_all(self, todo: list[dict]):
        total = len(todo)
        if not total:
            return
        done = 0
        started = time.monotonic()
        with ThreadPoolExecutor(max_workers=self.args.jobs) as pool:
            futures = [pool.submit(self.transfer, a) for a in todo]
            for _ in as_completed(futures):
                done += 1
                if done % 25 == 0 or done == total:
                    rate = self.stats.bytes / max(time.monotonic() - started, 1) / 1e6
                    log.info(
                        "files %d/%d  (%d failed, %.1f MB/s)", done, total, self.stats.failed, rate
                    )

    # -- metadata ---------------------------------------------------------

    def apply_asset_fields(self):
        """Description, rating, favorite. New uploads get the source values;
        existing copies only have gaps filled, never overwritten."""
        rating_groups: dict[int, list[str]] = {}
        favorites: list[str] = []
        for sid, did in self.idmap.items():
            a = self.assets.get(sid)
            if not a:
                continue
            exif = a.get("exifInfo") or {}
            desc = (exif.get("description") or "").strip()
            rating = exif.get("rating")
            is_new = sid in self.new_ids
            if not is_new and a.get("isFavorite"):
                favorites.append(did)
            if not desc and not rating:
                continue
            try:
                if not is_new:
                    cur = (self.dst.asset(did).get("exifInfo") or {})
                    if cur.get("description"):
                        desc = ""
                    if cur.get("rating"):
                        rating = None
                if desc:
                    self.dst.json("PUT", f"/assets/{did}", json={"description": desc})
                if rating:
                    rating_groups.setdefault(int(rating), []).append(did)
            except Exception as e:
                self.stats.error(f"description on {a.get('originalFileName')}: {e}")
        for rating, ids in rating_groups.items():
            for part in chunks(ids):
                self.dst.req("PUT", "/assets", json={"ids": part, "rating": rating})
        for part in chunks(favorites):
            self.dst.req("PUT", "/assets", json={"ids": part, "isFavorite": True})
        log.info(
            "asset fields: %d rated, %d favorites merged",
            sum(len(v) for v in rating_groups.values()),
            len(favorites),
        )

    def apply_tags(self):
        src_tags = self.src.json("GET", "/tags")
        plan: dict[str, list[str]] = {}
        for t in src_tags:
            ids = [self.idmap[x["id"]] for x in self.src.search(tag_id=t["id"]) if x["id"] in self.idmap]
            if ids:
                plan[t["value"]] = ids
        if not plan:
            log.info("tags: nothing to apply")
            return
        values = sorted(plan)
        dst_ids: dict[str, str] = {}
        for part in chunks(values, 200):
            for t in self.dst.json("PUT", "/tags", json={"tags": part}):
                dst_ids[t["value"]] = t["id"]
        links = 0
        for value in values:
            tid = dst_ids.get(value)
            if not tid:
                log.warning("tag %s was not created on the destination", value)
                continue
            for part in chunks(plan[value]):
                res = self.dst.json("PUT", f"/tags/{tid}/assets", json={"ids": part})
                links += sum(1 for r in res if r.get("success"))
        log.info("tags: %d tags, %d new links", len(values), links)

    def apply_albums(self):
        dst_me = self.dst.me()["id"]
        existing = {
            a["albumName"]: a
            for a in self.dst.json("GET", "/albums")
            if a.get("ownerId", dst_me) == dst_me
        }
        added = created = 0
        for alb in self.src_albums():
            ids = [self.idmap[x["id"]] for x in self.src.search(album_id=alb["id"]) if x["id"] in self.idmap]
            if not ids:
                continue
            target = existing.get(alb["albumName"])
            if not target:
                body = {"albumName": alb["albumName"]}
                if alb.get("description"):
                    body["description"] = alb["description"]
                target = self.dst.json("POST", "/albums", json=body)
                existing[alb["albumName"]] = target
                created += 1
            for part in chunks(ids):
                res = self.dst.json("PUT", f"/albums/{target['id']}/assets", json={"ids": part})
                added += sum(1 for r in res if r.get("success"))
        log.info("albums: %d created, %d assets added", created, added)

    # -- run --------------------------------------------------------------

    def run(self) -> int:
        a = self.args
        self.src_me = self.src.me()
        dst_me = self.dst.me()
        log.info("source user: %s   destination user: %s", self.src_me.get("email"), dst_me.get("email"))

        gz_src = gz_dst = None
        if not a.no_gz:
            gz_src = GzApi(a.src_gz or a.src, a.src_key, "source")
            gz_dst = GzApi(a.dst_gz or a.dst, a.dst_key, "destination")
            src_ok, dst_ok = gz_src.available(), gz_dst.available()
            if src_ok and dst_ok:
                log.info("Gadzoinks sidecar found on both servers")
            else:
                if src_ok and not dst_ok:
                    log.warning(
                        "source has Gadzoinks data but the destination sidecar was not found at %s/gz; "
                        "pass --dst-gz with the URL that routes /gz (e.g. the Caddy port). "
                        "Skipping Gadzoinks data.",
                        gz_dst.url,
                    )
                elif dst_ok and not src_ok:
                    log.info("no Gadzoinks sidecar on the source; skipping Gadzoinks data")
                else:
                    log.info("no Gadzoinks sidecar found; copying standard Immich data only")
                gz_src = gz_dst = None

        self.collect()
        todo = self.check()
        log.info(
            "plan: %d to copy, %d already on destination, %d in destination trash, %d unsupported",
            len(todo),
            len(self.idmap),
            self.stats.trashed_on_dst,
            self.stats.unsupported,
        )

        if a.dry_run:
            size = sum((x.get("exifInfo") or {}).get("fileSizeInByte") or 0 for x in todo)
            if size:
                log.info("dry run: about %.2f GB to transfer", size / 1e9)
            if gz_src:
                copy_gz(gz_src, None, {x: x for x in list(self.idmap) + [t["id"] for t in todo]}, True)
            log.info("dry run: nothing written")
            return 0

        self.transfer_all(todo)

        if not a.no_meta:
            self.apply_asset_fields()
        if not a.no_tags:
            self.apply_tags()
        if not a.no_albums:
            self.apply_albums()
        if gz_src and gz_dst:
            try:
                gz_errors = copy_gz(gz_src, gz_dst, self.idmap, False)
                if gz_errors:
                    self.stats.add(failed=gz_errors)
            except (ImmichError, requests.RequestException) as e:
                self.stats.error(f"gadzoinks copy: {e}")

        s = self.stats
        log.info(
            "done: %d uploaded (%.2f GB), %d already present, %d failed",
            s.uploaded,
            s.bytes / 1e9,
            s.duplicates,
            s.failed,
        )
        if s.errors:
            log.info("failures (re-run to retry):")
            for e in s.errors[:50]:
                log.info("  %s", e)
        return 1 if s.failed else 0


# ---------------------------------------------------------------------------
# Gadzoinks tables, Postgres to Postgres
# ---------------------------------------------------------------------------

class GzApi:
    """The Gadzoinks sidecar's migration endpoints (/gz/migrate/*).

    Bundles are exported from the source sidecar keyed by source asset id,
    re-keyed to destination asset ids, and imported into the destination
    sidecar, which applies its own conflict rules. Servers without the
    sidecar (plain Immich) are detected and skipped.
    """

    def __init__(self, url: str, key: str, label: str):
        self.url = url.rstrip("/")
        if self.url.endswith("/api"):
            self.url = self.url[:-4]
        self.label = label
        self.s = requests.Session()
        self.s.headers.update({"x-api-key": key, "Accept": "application/json"})
        self.batch = 200

    def available(self) -> bool:
        try:
            r = self.s.get(f"{self.url}/gz/migrate", timeout=(10, 30))
        except requests.RequestException as e:
            log.warning("%s: Gadzoinks sidecar not reachable (%s)", self.label, e)
            return False
        if not r.ok or "json" not in r.headers.get("content-type", ""):
            return False
        info = r.json()
        self.batch = min(self.batch, int(info.get("max_batch", self.batch)))
        return True

    def post(self, path: str, body: dict) -> dict:
        r = self.s.post(f"{self.url}{path}", json=body, timeout=(30, 600))
        if not r.ok:
            raise ImmichError(f"{self.label} sidecar {path}: HTTP {r.status_code} {r.text[:300]}")
        return r.json()

    def export(self, ids: list[str]) -> dict[str, dict]:
        return self.post("/gz/migrate/export", {"asset_ids": ids})["items"]

    def import_(self, items: list[dict]) -> dict:
        return self.post("/gz/migrate/import", {"items": items})


def copy_gz(src: GzApi, dst: GzApi | None, idmap: dict[str, str], dry_run: bool) -> int:
    pairs = list(idmap.items())
    found = 0
    totals = {"metadata": 0, "metadata_kept": 0, "tagger": 0}
    errors = 0
    for part in chunks(pairs, min(src.batch, dst.batch if dst else src.batch)):
        bundles = src.export([s for s, _ in part])
        found += len(bundles)
        if dry_run or not bundles or dst is None:
            continue
        items = [{"asset_id": idmap[sid], "bundle": b} for sid, b in bundles.items()]
        res = dst.import_(items)
        for k in totals:
            totals[k] += res.get(k, 0)
        for e in res.get("errors", []):
            errors += 1
            log.error("gadzoinks import %s: %s", e.get("asset_id"), e.get("error"))
        if res.get("skipped"):
            log.warning("destination sidecar skipped %d assets not owned by this user", len(res["skipped"]))
    if dry_run:
        log.info("dry run: %d assets have Gadzoinks data", found)
    else:
        log.info(
            "gadzoinks: %d bundles, %d metadata written, %d kept (destination had node data), "
            "%d tagger results copied",
            found,
            totals["metadata"],
            totals["metadata_kept"],
            totals["tagger"],
        )
    return errors


# ---------------------------------------------------------------------------


def main(argv=None) -> int:
    p = argparse.ArgumentParser(
        description="Copy assets, tags, albums and Gadzoinks data from one Immich server to another.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__.split("Setup:")[1] if __doc__ else None,
    )
    p.add_argument("--src", required=True, help="source server URL, e.g. http://old.example:2283")
    p.add_argument("--dst", required=True, help="destination server URL")
    p.add_argument("--src-key", default=os.environ.get("GZSYNC_SRC_KEY"))
    p.add_argument("--dst-key", default=os.environ.get("GZSYNC_DST_KEY"))
    p.add_argument("--src-gz", help="source URL that serves /gz (default: --src)")
    p.add_argument("--dst-gz", help="destination URL that serves /gz (default: --dst)")
    p.add_argument("--jobs", type=int, default=4, help="parallel file transfers (default 4)")
    p.add_argument("--album", action="append", help="only assets in this source album (repeatable)")
    p.add_argument("--taken-after", help="only assets taken on/after this date, YYYY-MM-DD")
    p.add_argument("--no-tags", action="store_true")
    p.add_argument("--no-albums", action="store_true")
    p.add_argument("--no-meta", action="store_true", help="skip description/rating/favorite")
    p.add_argument("--no-gz", action="store_true", help="skip Gadzoinks data")
    p.add_argument("--tmp", help="temp folder for in-flight files (default: system temp)")
    p.add_argument("--dry-run", action="store_true", help="show what would happen, write nothing")
    p.add_argument("-v", "--verbose", action="store_true")
    a = p.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if a.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
    )
    logging.getLogger("urllib3").setLevel(logging.WARNING)

    if not a.src_key or not a.dst_key:
        p.error("API keys required: --src-key/--dst-key or GZSYNC_SRC_KEY/GZSYNC_DST_KEY")
    if a.src.rstrip("/") == a.dst.rstrip("/"):
        p.error("source and destination are the same server")
    if MultipartEncoder is None:
        log.warning("requests-toolbelt not installed: large videos will be buffered in memory")

    try:
        return Migrator(a).run()
    except KeyboardInterrupt:
        log.error("interrupted; re-run to continue where it stopped")
        return 130
    except ImmichError as e:
        log.error("%s", e)
        return 2


if __name__ == "__main__":
    sys.exit(main())
