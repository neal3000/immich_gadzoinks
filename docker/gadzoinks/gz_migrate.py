"""Export and import of Gadzoinks data, for moving a library between servers.

Everything the sidecar stores about an asset travels as one self-contained
bundle keyed by the asset, with the serial ids of the dictionary tables
(gz_architecture, gz_lora) replaced by their natural keys, since those ids
differ from server to server:

    {
      "metadata":     {...gz_asset_metadata columns...} | null,
      "architecture": {"name": ..., "vendor_name": ...} | null,
      "loras":        [{"filename", "name", "architecture",
                        "architecture_vendor", "strength"}],
      "workflow":     {...} | null,
      "promptflow":   {...} | null,
      "tagger":       {"asset": {...}, "predictions": [...], "applied": [...]} | null
    }

A migration tool exports bundles from the source sidecar, swaps the source
asset ids for the destination's, and imports them into the destination
sidecar. Nothing here knows about the other server.

Both write and read endpoints require an Immich API key in `x-api-key`. The
key is checked against Immich (`/api/users/me`) and every asset in a request
must belong to that user; others are reported back as skipped. Prompts and
workflows are private data, so export is guarded as strictly as import.

Conflict rules on import:
    metadata          incoming wins, except that data written by the ComfyUI
                      node (meta_source 'gadzoinks') is never replaced by data
                      parsed from the file ('embedded')
    loras, workflow,
    promptflow        replaced together with the metadata row, left alone
                      when the metadata row was kept
    tagger            kept if this server already inferred the asset, so a
                      server's own model output is never overwritten
"""

from __future__ import annotations

import os
import time
import threading
from typing import Any, Callable

import psycopg2.extras
import requests as req
from fastapi import APIRouter, HTTPException, Request

VERSION = 1
MAX_BATCH = 500
KEY_TTL = 300

router = APIRouter()
_get_connection: Callable[[], Any] | None = None

_keys: dict[str, tuple[str, float]] = {}
_keys_lock = threading.Lock()


def init(get_connection: Callable[[], Any]) -> None:
    global _get_connection
    _get_connection = get_connection


def _immich_url() -> str:
    return os.environ.get("IMMICH_URL", "http://localhost:2281").rstrip("/")


def caller(request: Request) -> str:
    """Immich user id for the request's API key, cached briefly."""
    key = request.headers.get("x-api-key")
    if not key:
        raise HTTPException(401, "x-api-key header required")
    now = time.monotonic()
    with _keys_lock:
        hit = _keys.get(key)
        if hit and hit[1] > now:
            return hit[0]
    try:
        r = req.get(
            f"{_immich_url()}/api/users/me", headers={"x-api-key": key}, timeout=15
        )
    except req.RequestException as e:
        raise HTTPException(502, f"cannot reach Immich to check the API key: {e}")
    if r.status_code in (401, 403):
        raise HTTPException(401, "invalid API key")
    if not r.ok:
        raise HTTPException(502, f"Immich returned {r.status_code} checking the API key")
    user_id = r.json()["id"]
    with _keys_lock:
        _keys[key] = (user_id, now + KEY_TTL)
    return user_id


def _ids(body: Any, field: str) -> list:
    items = body.get(field) if isinstance(body, dict) else None
    if not isinstance(items, list):
        raise HTTPException(400, f"'{field}' must be a list")
    if len(items) > MAX_BATCH:
        raise HTTPException(400, f"at most {MAX_BATCH} per request")
    return items


def _owned(cur, user_id: str, ids: list[str]) -> set[str]:
    cur.execute(
        'SELECT id::text AS id FROM asset WHERE id = ANY(%s::uuid[]) AND "ownerId" = %s '
        'AND "deletedAt" IS NULL',
        [ids, user_id],
    )
    return {r["id"] for r in cur.fetchall()}


def _columns(cur, table: str) -> list[str]:
    cur.execute(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = 'public' AND table_name = %s ORDER BY ordinal_position",
        [table],
    )
    return [r["column_name"] for r in cur.fetchall()]


def _valid_uuid(s: Any) -> bool:
    import uuid

    try:
        uuid.UUID(str(s))
        return True
    except ValueError:
        return False


# ---------------------------------------------------------------------------


@router.get("/gz/migrate")
async def migrate_info():
    return {"version": VERSION, "max_batch": MAX_BATCH}


@router.post("/gz/migrate/export")
async def migrate_export(request: Request):
    user_id = caller(request)
    ids = [i for i in _ids(await request.json(), "asset_ids") if _valid_uuid(i)]
    out: dict[str, dict] = {}
    conn = _get_connection()
    try:
        cur = conn.cursor()
        mine = list(_owned(cur, user_id, ids))
        skipped = [i for i in ids if i not in set(mine)]
        if not mine:
            return {"version": VERSION, "items": {}, "skipped": skipped}

        def bundle(aid: str) -> dict:
            if aid not in out:
                out[aid] = {
                    "metadata": None,
                    "architecture": None,
                    "loras": [],
                    "workflow": None,
                    "promptflow": None,
                    "tagger": None,
                }
            return out[aid]

        cur.execute(
            "SELECT m.*, m.asset_id::text AS asset_id, a.name AS _arch, a.vendor_name AS _vendor "
            "FROM gz_asset_metadata m LEFT JOIN gz_architecture a ON a.id = m.architecture_id "
            "WHERE m.asset_id = ANY(%s::uuid[])",
            [mine],
        )
        for r in cur.fetchall():
            r = dict(r)
            b = bundle(r.pop("asset_id"))
            arch, vendor = r.pop("_arch"), r.pop("_vendor")
            r.pop("architecture_id", None)
            b["metadata"] = r
            if arch:
                b["architecture"] = {"name": arch, "vendor_name": vendor}

        cur.execute(
            "SELECT al.asset_id::text AS asset_id, al.strength, l.filename, l.name, "
            "a.name AS architecture, a.vendor_name AS architecture_vendor "
            "FROM gz_asset_lora al JOIN gz_lora l ON l.id = al.lora_id "
            "LEFT JOIN gz_architecture a ON a.id = l.architecture_id "
            "WHERE al.asset_id = ANY(%s::uuid[])",
            [mine],
        )
        for r in cur.fetchall():
            r = dict(r)
            bundle(r.pop("asset_id"))["loras"].append(r)

        for table, col in (("gz_workflow", "workflow"), ("gz_promptflow", "promptflow")):
            cur.execute(
                f"SELECT asset_id::text AS asset_id, {col} FROM {table} WHERE asset_id = ANY(%s::uuid[])",
                [mine],
            )
            for r in cur.fetchall():
                bundle(r["asset_id"])[col] = r[col]

        if _columns(cur, "gz_tag_asset"):
            cur.execute(
                "SELECT *, asset_id::text AS asset_id FROM gz_tag_asset WHERE asset_id = ANY(%s::uuid[])",
                [mine],
            )
            for r in cur.fetchall():
                r = dict(r)
                bundle(r.pop("asset_id"))["tagger"] = {"asset": r, "predictions": [], "applied": []}
            for table, key in (("gz_tag_prediction", "predictions"), ("gz_tag_applied", "applied")):
                cur.execute(
                    f"SELECT *, asset_id::text AS asset_id FROM {table} WHERE asset_id = ANY(%s::uuid[])",
                    [mine],
                )
                for r in cur.fetchall():
                    r = dict(r)
                    aid = r.pop("asset_id")
                    t = out.get(aid, {}).get("tagger")
                    if t is not None:
                        t[key].append(r)
        conn.rollback()
    finally:
        conn.close()
    return {"version": VERSION, "items": out, "skipped": skipped}


class _Importer:
    def __init__(self, cur):
        self.cur = cur
        self.arch_ids: dict[str, int] = {}
        self.lora_ids: dict[str, int] = {}
        self.meta_cols = set(_columns(cur, "gz_asset_metadata")) - {"asset_id", "architecture_id"}
        self.tag_cols = {
            t: set(_columns(cur, t)) - {"asset_id"}
            for t in ("gz_tag_asset", "gz_tag_prediction", "gz_tag_applied")
        }

    def arch(self, name, vendor):
        if not name:
            return None
        if name not in self.arch_ids:
            self.cur.execute(
                "INSERT INTO gz_architecture (name, vendor_name) VALUES (%s, %s) "
                "ON CONFLICT (name) DO NOTHING",
                [name, vendor],
            )
            self.cur.execute("SELECT id FROM gz_architecture WHERE name = %s", [name])
            self.arch_ids[name] = self.cur.fetchone()["id"]
        return self.arch_ids[name]

    def lora(self, lo: dict):
        fn = lo.get("filename")
        if fn not in self.lora_ids:
            self.cur.execute(
                "INSERT INTO gz_lora (filename, name, architecture_id) VALUES (%s, %s, %s) "
                "ON CONFLICT (filename) DO NOTHING",
                [fn, lo.get("name"), self.arch(lo.get("architecture"), lo.get("architecture_vendor"))],
            )
            self.cur.execute("SELECT id FROM gz_lora WHERE filename = %s", [fn])
            self.lora_ids[fn] = self.cur.fetchone()["id"]
        return self.lora_ids[fn]

    @staticmethod
    def _val(v):
        return psycopg2.extras.Json(v) if isinstance(v, (dict, list)) else v

    def _insert(self, table, row: dict, tail: str, allowed: set[str]) -> bool:
        cols = [c for c in row if c in allowed or c == "asset_id"]
        sql = "INSERT INTO {} ({}) VALUES ({}) {}".format(
            table,
            ", ".join(f'"{c}"' for c in cols),
            ", ".join(["%s"] * len(cols)),
            tail,
        )
        self.cur.execute(sql + " RETURNING 1", [self._val(row[c]) for c in cols])
        return self.cur.fetchone() is not None

    def apply(self, aid: str, b: dict) -> dict[str, bool]:
        cur = self.cur
        cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", [aid])
        done = {"metadata": False, "tagger": False}

        meta = b.get("metadata")
        if isinstance(meta, dict):
            row = {k: v for k, v in meta.items() if k in self.meta_cols}
            row["asset_id"] = aid
            arch = b.get("architecture") or {}
            row["architecture_id"] = self.arch(arch.get("name"), arch.get("vendor_name"))
            allowed = self.meta_cols | {"architecture_id"}
            sets = ", ".join(f'"{c}" = EXCLUDED."{c}"' for c in row if c != "asset_id")
            guard = ""
            if "meta_source" in self.meta_cols:
                guard = (
                    " WHERE gz_asset_metadata.meta_source IS DISTINCT FROM 'gadzoinks'"
                    " OR EXCLUDED.meta_source = 'gadzoinks'"
                )
            done["metadata"] = self._insert(
                "gz_asset_metadata", row, f"ON CONFLICT (asset_id) DO UPDATE SET {sets}{guard}", allowed
            )

        if done["metadata"]:
            cur.execute("DELETE FROM gz_asset_lora WHERE asset_id = %s", [aid])
            for lo in b.get("loras") or []:
                if not isinstance(lo, dict) or not lo.get("filename"):
                    continue
                cur.execute(
                    "INSERT INTO gz_asset_lora (asset_id, lora_id, strength) VALUES (%s, %s, %s) "
                    "ON CONFLICT (asset_id, lora_id) DO UPDATE SET strength = EXCLUDED.strength",
                    [aid, self.lora(lo), lo.get("strength")],
                )
            for table, col in (("gz_workflow", "workflow"), ("gz_promptflow", "promptflow")):
                graph = b.get(col)
                if graph:
                    cur.execute(
                        f"INSERT INTO {table} (asset_id, {col}) VALUES (%s, %s) "
                        f"ON CONFLICT (asset_id) DO UPDATE SET {col} = EXCLUDED.{col}",
                        [aid, psycopg2.extras.Json(graph)],
                    )

        tagger = b.get("tagger")
        if isinstance(tagger, dict) and self.tag_cols["gz_tag_asset"] and isinstance(tagger.get("asset"), dict):
            row = {k: v for k, v in tagger["asset"].items() if k in self.tag_cols["gz_tag_asset"]}
            row["asset_id"] = aid
            done["tagger"] = self._insert(
                "gz_tag_asset", row, "ON CONFLICT (asset_id) DO NOTHING", self.tag_cols["gz_tag_asset"]
            )
            if done["tagger"]:
                for table, key in (("gz_tag_prediction", "predictions"), ("gz_tag_applied", "applied")):
                    allowed = self.tag_cols[table]
                    for r in tagger.get(key) or []:
                        if not isinstance(r, dict):
                            continue
                        row = {k: v for k, v in r.items() if k in allowed}
                        row["asset_id"] = aid
                        self._insert(table, row, "ON CONFLICT DO NOTHING", allowed)
        return done


@router.post("/gz/migrate/import")
async def migrate_import(request: Request):
    user_id = caller(request)
    items = _ids(await request.json(), "items")
    pairs = [
        (i.get("asset_id"), i.get("bundle"))
        for i in items
        if isinstance(i, dict) and _valid_uuid(i.get("asset_id")) and isinstance(i.get("bundle"), dict)
    ]
    result = {"metadata": 0, "metadata_kept": 0, "tagger": 0, "skipped": [], "errors": []}
    conn = _get_connection()
    try:
        cur = conn.cursor()
        mine = _owned(cur, user_id, [p[0] for p in pairs])
        imp = _Importer(cur)
        for aid, b in pairs:
            if aid not in mine:
                result["skipped"].append(aid)
                continue
            cur.execute("SAVEPOINT gz_item")
            try:
                done = imp.apply(aid, b)
                cur.execute("RELEASE SAVEPOINT gz_item")
            except Exception as e:
                cur.execute("ROLLBACK TO SAVEPOINT gz_item")
                imp.arch_ids.clear()
                imp.lora_ids.clear()
                result["errors"].append({"asset_id": aid, "error": str(e)[:300]})
                continue
            if done["metadata"]:
                result["metadata"] += 1
            elif b.get("metadata"):
                result["metadata_kept"] += 1
            if done["tagger"]:
                result["tagger"] += 1
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return result
