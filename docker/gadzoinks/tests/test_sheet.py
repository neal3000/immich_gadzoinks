# Usage, from docker/gadzoinks:  python tests/test_sheet.py
# Uses a drawn sheet and a stand-in Immich. With --model it also runs the real background
# removal (170 MB, downloaded to $HF_HOME); otherwise a simple stand-in.
import hashlib, json, os, re, sys, threading, time, uuid
from email.parser import BytesParser
from email.policy import HTTP
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import gz_sheet

SKIN, HAIR, RED, BLUE = (150, 185, 235), (30, 40, 70), (50, 50, 200), (160, 80, 40)


def person(img, cx, top, view):
    """About 800 high. BGR colours."""
    w = 38 if view.startswith("side") else 75
    cv2.ellipse(img, (cx, top + 55), (42, 55), 0, 0, 360, HAIR, -1)
    if view == "front":
        cv2.ellipse(img, (cx, top + 65), (32, 42), 0, 0, 360, SKIN, -1)
    if view == "side-right":
        cv2.ellipse(img, (cx + 18, top + 65), (20, 38), 0, 0, 360, SKIN, -1)
    if view == "side-left":
        cv2.ellipse(img, (cx - 18, top + 65), (20, 38), 0, 0, 360, SKIN, -1)
    cv2.rectangle(img, (cx - 12, top + 95), (cx + 12, top + 130), SKIN, -1)
    cv2.rectangle(img, (cx - w, top + 125), (cx + w, top + 420), RED, -1)
    for s in ((0,) if w < 50 else (-1, 1)):
        x = cx + s * 38
        cv2.rectangle(img, (x - 17, top + 415), (x + 17, top + 800), BLUE, -1)


def sheet(sides=("side-right",)):
    img = np.full((1000, 2000, 3), 235, np.uint8)
    x = 200
    for view in ("front", *sides, "back"):
        person(img, x, 100, view)
        x += 330
    # A close-up: head and shoulders, cut off straight.
    cv2.ellipse(img, (1700, 250), (110, 140), 0, 0, 360, SKIN, -1)
    cv2.rectangle(img, (1500, 380), (1900, 600), RED, -1)
    return img


def names():
    s = gz_sheet.split_name
    assert s("sheetB_6296_00001_.png") == ("sheetB", "6296")
    assert s("sheetB_6296_00012_ (2).png") == ("sheetB", "6296")
    assert s("sheetB_62961_00001_.png") == ("sheetB", "62961")
    assert s("sheetB_00001_.png") == ("sheetB", None), "the counter is not an id"
    assert s("ComfyUI_00001_.png") == ("ComfyUI", None)
    assert s("6296_00001_.png") == ("sheet", "6296")
    assert s("tiki_v2_777_blue.png") == ("tiki_v2_blue", "777")
    assert gz_sheet.clean_id(" Jane Doe/2 ") == "Jane-Doe2"
    assert gz_sheet.generated_id("a") == gz_sheet.generated_id("a") != gz_sheet.generated_id("b")
    for bad in ("", "//", "__"):
        try:
            gz_sheet.clean_id(bad)
        except ValueError:
            continue
        raise AssertionError(bad)


def finding():
    figs = gz_sheet.find_figures(sheet())
    assert [f.kind for f in figs] == ["front", "side", "back"], [f.kind for f in figs]
    views, warnings = gz_sheet.choose_views(figs)
    assert {k: (v.figure.index, v.mirrored) for k, v in views.items()} == {
        "front": (1, False), "back": (3, False), "left": (2, True), "right": (2, False)}, views
    assert any("flipped" in w for w in warnings)
    assert "left" not in gz_sheet.choose_views(figs, mirror=False)[0]
    night = sheet()  # dark clothes on a dark backdrop
    for color, new in ((RED, (28, 28, 28)), (BLUE, (30, 30, 30)), (HAIR, (20, 20, 20)), ((235,) * 3, (50, 50, 50))):
        night[(night == color).all(axis=2)] = new
    figs_n = gz_sheet.find_figures(night)
    assert [f.kind for f in figs_n] == ["front", "side", "back"], figs_n
    for way in (-1, 1):  # a carved figure: no skin to go by, and soles as wide as the body
        wood = sheet()
        side = wood[:, 440:620]
        side[(side != 235).any(axis=2)] = HAIR
        cv2.rectangle(wood, (530 - 17, 860), (530 + way * 70, 899), HAIR, -1)
        found = [f for f in gz_sheet.find_figures(wood) if f.kind == "side"]
        assert [f.facing for f in found] == ["left" if way < 0 else "right"], found
    figs = gz_sheet.find_figures(sheet(("side-right", "side-left")))
    views, warnings = gz_sheet.choose_views(figs)
    assert views["right"].figure.index == 2 and views["left"].figure.index == 3 and not warnings, warnings
    ponytail = sheet()
    cv2.ellipse(ponytail, (285, 190), (45, 60), 0, 0, 360, HAIR, -1)
    views, warnings = gz_sheet.choose_views(gz_sheet.find_figures(ponytail))
    assert "left" not in views and any("symmetrical" in w for w in warnings), warnings
    shaded = sheet()  # a darker arm and a parting off centre are not a difference
    cv2.rectangle(shaded, (255, 225), (275, 520), (35, 35, 160), -1)
    views, _ = gz_sheet.choose_views(gz_sheet.find_figures(shaded))
    assert views["left"].mirrored
    braid = sheet()  # in front of the body, so the outline stays the same
    cv2.rectangle(braid, (225, 200), (250, 380), HAIR, -1)
    views, warnings = gz_sheet.choose_views(gz_sheet.find_figures(braid))
    assert "left" not in views and any("symmetrical" in w for w in warnings), warnings
    assert gz_sheet.find_figures(np.full((500, 500, 3), 235, np.uint8)) == []


class FakeImmich(BaseHTTPRequestHandler):
    assets, tags, links, albums, trashed = {}, {}, {}, {}, set()

    def log_message(self, *a): pass

    def reply(self, body, status=200, kind="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def handle_all(self):
        c = FakeImmich
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        path = self.path.removeprefix("/api")
        if self.headers.get("x-api-key") not in ("key", "other"):
            return self.reply({"message": "Invalid API key"}, 401)
        def public(i):
            a = c.assets[i]
            return {"id": i, "originalFileName": a["name"], "type": "IMAGE", "fileCreatedAt": a["when"], "isTrashed": i in c.trashed}
        body = json.loads(raw) if raw and "json" in self.headers.get("Content-Type", "") else {}
        route = (self.command, re.sub(r"[0-9a-f-]{36}", "ID", path))
        ref = (re.findall(r"[0-9a-f-]{36}", path) or [None])[0]
        if route[1].startswith("/assets/ID") and ref not in c.assets:
            return self.reply({"message": "Not found or no asset.read access"}, 400)
        if route == ("GET", "/assets/ID"): return self.reply(public(ref))
        if route == ("GET", "/assets/ID/original"): return self.reply(c.assets[ref]["data"], kind="image/png")
        if route == ("GET", "/tags"): return self.reply([{"id": i, "value": v} for v, i in c.tags.items()])
        if route == ("PUT", "/tags"):
            for v in body["tags"]: c.tags.setdefault(v, str(uuid.uuid4()))
            return self.reply([{"id": c.tags[v], "value": v} for v in body["tags"]])
        if route == ("PUT", "/tags/ID/assets"):
            c.links.setdefault(ref, set()).update(body["ids"]); return self.reply([{"id": i, "success": True} for i in body["ids"]])
        if route == ("DELETE", "/tags/ID/assets"):
            c.links[ref] -= set(body["ids"]); return self.reply([])
        if route == ("POST", "/search/metadata"):
            found = [i for i in c.links.get(body["tagIds"][0], ()) if i not in c.trashed]
            return self.reply({"assets": {"items": [public(i) for i in found], "nextPage": None}})
        if route == ("POST", "/assets"):
            m = BytesParser(policy=HTTP).parsebytes(b"Content-Type: " + self.headers["Content-Type"].encode() + b"\r\n\r\n" + raw)
            part = next(p for p in m.iter_parts() if p.get_filename())
            data = part.get_payload(decode=True)
            for i, a in c.assets.items():
                if a["data"] == data: return self.reply({"id": i, "status": "duplicate"})
            when = next(p for p in m.iter_parts() if 'name="fileCreatedAt"' in p["Content-Disposition"]).get_content().strip()
            i = str(uuid.uuid4()); c.assets[i] = {"name": part.get_filename(), "data": data, "when": when}
            return self.reply({"id": i, "status": "created"}, 201)
        if route == ("POST", "/trash/restore/assets"):
            c.trashed -= set(body["ids"]); return self.reply({"count": 1})
        if route == ("GET", "/albums"): return self.reply([{"id": i, "albumName": a[0]} for i, a in c.albums.items()])
        if route == ("POST", "/albums"):
            i = str(uuid.uuid4()); c.albums[i] = (body["albumName"], set(body["assetIds"])); return self.reply({"id": i}, 201)
        if route == ("PUT", "/albums/ID/assets"):
            c.albums[ref][1].update(body["ids"]); return self.reply([])
        self.reply({"message": f"unexpected {route}"}, 500)

    do_GET = do_PUT = do_POST = do_DELETE = handle_all


class SimpleMatte:
    PASSES = gz_sheet.Matte.PASSES

    def __call__(self, crop, step):
        for _ in range(self.PASSES): step()
        return gz_sheet._fill_holes(gz_sheet._seed_mask(crop))


def api():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeImmich)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    os.environ["IMMICH_URL"] = f"http://127.0.0.1:{server.server_port}"
    import gz_sheet_api
    app = FastAPI(); app.include_router(gz_sheet_api.router)
    http = TestClient(app, headers={"x-api-key": "key"})

    def add(name, img):
        i = str(uuid.uuid4())
        FakeImmich.assets[i] = {"name": name, "data": gz_sheet.encode(img), "when": "2026-12-01T00:00:00.000Z"}
        return i

    def split(status="done", key="key", **body):
        r = http.post("/gz/sheet/split", json=body, headers={"x-api-key": key})
        assert r.status_code == 202, r.text
        job = r.json()
        while job["status"] in ("queued", "running"):
            time.sleep(0.05)
            job = http.get(f"/gz/sheet/jobs/{job['job_id']}", headers={"x-api-key": key}).json()
        assert job["status"] == status, job
        return job

    def under(tag):
        return FakeImmich.links.get(FakeImmich.tags.get(tag), set())

    one = add("sheetB_6296_00001_.png", sheet())
    found = http.post("/gz/sheet/detect", json={"asset_id": one}).json()
    assert (found["id"], found["id_source"], len(found["figures"]), found["existing"]) == ("6296", "filename", 3, {}), found
    assert not under("front_6296"), "detect changes nothing"

    job = split(asset_id=one)
    assert [v["file_name"] for v in job["views"]] == [f"sheetB_6296_{v}.png" for v in ("front", "back", "left", "right")]
    assert [v["mirrored"] for v in job["views"]] == [False, False, True, False] and job["progress"] == 1
    for v in job["views"]:
        assert v["tag"] == f"{v['view']}_6296" and under(v["tag"]) == {v["asset_id"]}
        assert FakeImmich.assets[v["asset_id"]]["when"] == "2026-12-01T00:00:00.000Z"
    assert [(n, len(a)) for n, a in FakeImmich.albums.values()] == [("Character Views", 4)]
    shapes = {cv2.imdecode(np.frombuffer(FakeImmich.assets[v["asset_id"]]["data"], np.uint8), -1).shape for v in job["views"]}
    assert len(shapes) == 1 and next(iter(shapes))[0] == next(iter(shapes))[1], shapes
    first = {v["view"]: v["asset_id"] for v in job["views"]}
    assert under("character_6296") == {one, *first.values()}, "the views and the sheet"
    assert under("sheet_6296") == {one}
    by_hand = add("beach.png", sheet()[:400])
    under("character_6296").add(by_hand)

    # The same id again needs a decision, and then a tag still finds one image.
    two = add("other_6296_00001_.png", sheet(("side-right", "side-left"))[:, ::-1].copy())
    assert http.post("/gz/sheet/split", json={"asset_id": two}).status_code == 409
    assert set(http.post("/gz/sheet/detect", json={"asset_id": two}).json()["existing"]) == {"front", "back", "left", "right"}
    job = split(asset_id=two, replace=True, views={"front": {"figure": 4}, "back": {"figure": 1}})
    assert under("front_6296") == {job["views"][0]["asset_id"]} and not under("left_6296")
    assert first["front"] in FakeImmich.assets, "old views are kept"
    assert under("character_6296") == {one, two, by_hand, *(v["asset_id"] for v in job["views"])}, "without the old views"
    assert under("sheet_6296") == {two}, "the tag moves with the id"

    # Given and generated ids.
    job = split(asset_id=one, id="Jane", size=512, background="transparent", album=None)
    assert job["views"][0]["file_name"] == "sheetB_Jane_front.png" and under("front_Jane")
    data = FakeImmich.assets[job["views"][0]["asset_id"]]["data"]
    assert cv2.imdecode(np.frombuffer(data, np.uint8), -1).shape == (512, 512, 4)
    three = add("ComfyUI_00001_.png", sheet())
    found = http.post("/gz/sheet/detect", json={"asset_id": three}).json()
    assert found["id_source"] == "generated" and found["id"] == gz_sheet.generated_id(three)

    # Identical pictures aren't stored twice, and come back from the trash.
    FakeImmich.trashed.add(first["front"])
    FakeImmich.links[FakeImmich.tags["front_6296"]].clear(); FakeImmich.links[FakeImmich.tags["back_6296"]].clear()
    job = split(asset_id=one)
    assert job["views"][0]["asset_id"] == first["front"] and first["front"] not in FakeImmich.trashed

    # A box instead of a figure number.
    x, y, w, h = found["figures"][0]["box"]
    split(asset_id=three, views={"front": {"box": [x - 5, y - 5, w + 10, h + 10]}})

    # Refusals.
    missing = {"asset_id": str(uuid.uuid4())}
    assert http.post("/gz/sheet/detect", json=missing).status_code == 400
    assert http.post("/gz/sheet/detect", json={"asset_id": "../x"}).status_code == 422
    assert http.post("/gz/sheet/detect", json={"asset_id": one}, headers={"x-api-key": "bad"}).status_code == 401
    assert http.post("/gz/sheet/split", json={"asset_id": one, "id": "x1", "views": {"top": {"figure": 1}}}).status_code == 422
    assert "no figure 9" in split("failed", asset_id=one, id="x2", views={"front": {"figure": 9}})["error"]
    assert "no full-body" in split("failed", asset_id=add("blank_555.png", np.full((400, 400, 3), 235, np.uint8)))["error"]
    mine = split(asset_id=one, id="x3")["job_id"]
    assert http.get(f"/gz/sheet/jobs/{mine}", headers={"x-api-key": "other"}).status_code == 404
    del http.headers["x-api-key"]
    assert http.post("/gz/sheet/detect", json={"asset_id": one}).status_code == 401


def model():
    matte = gz_sheet.get_matte()
    img = sheet()
    views, _ = gz_sheet.choose_views(gz_sheet.find_figures(img))
    start = time.time()
    out = gz_sheet.render(img, views, matte)
    print(f"  real model: {time.time() - start:.0f} s for one sheet on {os.cpu_count()} cores")
    cv2.imwrite("/tmp/sheet_views.png", np.hstack([cv2.resize(p, (500, 500)) for p in out.values()]))
    cv2.imwrite("/tmp/sheet_in.png", img)


if __name__ == "__main__":
    real = "--model" in sys.argv
    checks = [names, finding, api] + ([model] if real else [])
    get = gz_sheet.get_matte
    for check in checks:
        gz_sheet.get_matte = get if check is model else (lambda log=print: SimpleMatte())
        check()
        print(f"ok  {check.__name__}")
