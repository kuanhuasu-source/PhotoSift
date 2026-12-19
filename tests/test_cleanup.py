from __future__ import annotations

import shutil
import time
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from photosift import cleanup, local_vlm, pipeline
from photosift.jobs import Job
from photosift.server import create_app

from .conftest import make_photo
from .test_server import wait


@pytest.fixture
def shoot(ctx, tmp_path, monkeypatch):
    """A day's shoot: good frames, a burst with one soft frame, a blurred photo, a misfire, a dark one, a RAW pair."""
    root = tmp_path / "day"
    t = datetime(2026, 12, 19, 10, 0)
    for i in range(4):
        make_photo(root / f"G{i}.jpg", seed=i, when=t + timedelta(minutes=10 * i))
    for k in range(3):  # one burst; the last frame clearly softer than the first two
        make_photo(root / f"B{k}.jpg", seed=40, when=t + timedelta(hours=1, seconds=k), variant=k * 2, blur=6 if k == 2 else 0)
    make_photo(root / "soft.jpg", seed=60, when=t + timedelta(hours=2), blur=9)
    Image.new("RGB", (900, 600), (3, 3, 3)).save(root / "black.jpg", "JPEG")  # the lens cap
    make_photo(root / "dark.jpg", seed=70, when=t + timedelta(hours=3), brightness=0.3)
    make_photo(root / "pair.jpg", seed=80, when=t + timedelta(hours=4), blur=9)
    (root / "pair.ARW").write_bytes(b"raw bytes")
    ctx.db.run("INSERT INTO folders(path, added_at) VALUES (?,?)", (str(root), time.time()))
    result = pipeline.analyze(ctx, Job(1, "a", "t"))
    ids = {r["filename"]: r["id"] for r in ctx.db.all("SELECT id, filename FROM photos")}
    bin_ = tmp_path / "Trash"
    bin_.mkdir()
    moved: list[str] = []

    def fake_trash(path):
        moved.append(path.name)
        shutil.move(str(path), bin_ / path.name)

    monkeypatch.setattr(cleanup, "_trash", fake_trash)
    return ctx, ids, result, root, moved


def _items(st):
    return {it["file"]: {**it, "group": g["k"]} for g in st["groups"] for it in g["items"]}


def test_reasons_thresholds():
    r = {"flags": [], "sharp": 50.0, "exposure": 80.0, "vlm": None}
    assert cleanup.reasons(r, {"mean": 120, "std": 40}, 22) == []
    assert [(x["k"], x["level"]) for x in cleanup.reasons({**r, "sharp": 10.0}, None, 22)] == [("blurry", "sure")]
    assert [(x["k"], x["level"]) for x in cleanup.reasons({**r, "sharp": 18.0}, None, 22)] == [("blurry", "doubt")]
    assert cleanup.reasons(r, {"mean": 4, "std": 2}, 22)[0]["level"] == "sure"
    dark = cleanup.reasons({**r, "flags": ["underexposed"]}, None, 22)
    assert [(x["k"], x["level"]) for x in dark] == [("dark", "doubt")]  # might be a night scene: the model decides
    night = cleanup.reasons({**r, "sharp": 3.0, "flags": ["underexposed", "low_contrast"]}, None, 22)
    assert {x["level"] for x in night} == {"doubt"}  # dark frames measure soft: never ticked on that alone
    bright = cleanup.reasons({**r, "flags": '["overexposed"]', "exposure": 20.0}, None, 22)
    assert [(x["k"], x["level"]) for x in bright] == [("bright", "sure")]
    comp = cleanup.reasons({**r, "vlm": '{"composition": 2}'}, None, 22)
    assert [(x["k"], x["level"]) for x in comp] == [("model", "doubt")]


def test_scan_after_analysis(shoot):
    ctx, ids, result, *_ = shoot
    assert result["cleanup"]["listed"] >= 4
    st = cleanup.state(ctx)
    it = _items(st)
    assert it["black.jpg"]["group"] == "misfire" and it["black.jpg"]["on"]
    assert it["soft.jpg"]["on"] and it["pair.jpg"]["on"]
    assert "B2.jpg" in it and any(x["k"] in ("burst", "blurry") for x in it["B2.jpg"]["reasons"])
    assert not any(f.startswith("G") for f in it)  # good photos are not listed
    # the sharpest frame of the burst is never ticked
    best = max(("B0.jpg", "B1.jpg"), key=lambda f: ctx.db.val("SELECT sharp FROM photos WHERE id=?", (ids[f],)))
    assert not it.get(best, {}).get("on")
    assert ctx.db.val("SELECT protect FROM cleanup WHERE photo_id=?", (ids[best],)) == 1 or best not in it
    assert st["bytes"] > 0 and st["selected"] == sum(1 for v in it.values() if v["on"])


def test_user_choice_and_protected(shoot):
    ctx, ids, *_ = shoot
    cleanup.decide(ctx, [ids["soft.jpg"]], False)
    cleanup.decide(ctx, [ids["G0.jpg"]], True)  # not listed: nothing to tick
    assert not _items(cleanup.state(ctx))["soft.jpg"]["on"]
    cleanup.decide(ctx, [ids["soft.jpg"]], None)
    assert _items(cleanup.state(ctx))["soft.jpg"]["on"]
    # a photo the user picked or rated leaves the list, and a rescan keeps the user's word on the rest
    ctx.db.run("UPDATE photos SET rating=3 WHERE id=?", (ids["pair.jpg"],))
    cleanup.decide(ctx, [ids["black.jpg"]], False)
    cleanup.scan(ctx)
    it = _items(cleanup.state(ctx))
    assert "pair.jpg" not in it
    assert not it["black.jpg"]["on"]


def test_model_checks_doubtful(shoot, monkeypatch):
    ctx, ids, *_ = shoot
    calls = []

    class Stub:
        model = "stub"

        def __init__(self, *a, **k):
            pass

        def chat_json(self, system, user, images, schema, max_tokens=0):
            calls.append(1)
            assert "剪影" in system and images
            # says the dark one was meant to look so (but also asks to delete, which an intended look overrides)
            return {"delete": True, "problems": ["太暗"], "intended": True, "why": "夜景"}

    monkeypatch.setattr(local_vlm, "LocalVLM", Stub)
    todo = cleanup.to_check(ctx)
    assert ids["dark.jpg"] in todo and ids["black.jpg"] not in todo  # sure ones are not asked about
    out = cleanup.check(ctx)
    assert out["checked"] == len(todo) == len(calls)
    it = _items(cleanup.state(ctx))
    assert it["dark.jpg"]["model"]["intended"] and not it["dark.jpg"]["on"]
    assert cleanup.to_check(ctx) == []
    # everything: the rest are looked at for composition, and the ones the model finds fine stay off the list
    n = len(cleanup.to_check(ctx, everything=True))
    assert n > 0

    class Fine(Stub):
        def chat_json(self, *a, **k):
            return {"delete": False, "problems": [], "intended": False, "why": ""}

    monkeypatch.setattr(local_vlm, "LocalVLM", Fine)
    listed = cleanup.state(ctx)["listed"]
    assert cleanup.check(ctx, everything=True)["checked"] == n
    assert cleanup.state(ctx)["listed"] <= listed and "G0.jpg" not in _items(cleanup.state(ctx))


def test_trash_moves_originals_and_raw(shoot):
    ctx, ids, _, root, moved = shoot
    ctx.preview(ids["soft.jpg"], 800)
    st = cleanup.state(ctx)
    n = st["selected"]
    out = cleanup.trash(ctx)
    assert out["trashed"] == n and not out["failed"] and out["bytes"] > 0
    assert "pair.ARW" in moved and "pair.jpg" in moved and not (root / "pair.ARW").exists()
    assert not (root / "soft.jpg").exists() and (root / "G0.jpg").exists()
    left = {r["filename"] for r in ctx.db.all("SELECT filename FROM photos")}
    assert "soft.jpg" not in left and "black.jpg" not in left and {"G0.jpg", "G1.jpg"} <= left
    assert ctx.db.val("SELECT COUNT(*) FROM cleanup WHERE photo_id=?", (ids["soft.jpg"],)) == 0
    assert cleanup.state(ctx)["selected"] == 0


def test_trash_keeps_going_past_a_failure(shoot, monkeypatch):
    ctx, ids, *_ = shoot

    def boom(path):
        if path.name == "black.jpg":
            raise OSError("permission denied")
        path.unlink()

    monkeypatch.setattr(cleanup, "_trash", boom)
    n = cleanup.state(ctx)["selected"]
    out = cleanup.trash(ctx)
    assert out["trashed"] == n - 1 and out["failed"][0]["file"] == "black.jpg"
    assert ctx.db.val("SELECT COUNT(*) FROM photos WHERE id=?", (ids["black.jpg"],)) == 1


def test_http(shoot):
    ctx, ids, *_ = shoot
    c = TestClient(create_app(ctx))
    st = c.get("/api/cleanup").json()
    assert st["listed"] >= 4 and st["groups"][0]["label"]
    st = c.post("/api/cleanup/select", json={"ids": [ids["soft.jpg"]], "sel": False}).json()
    assert not _items(st)["soft.jpg"]["on"]
    wait(c, c.post("/api/cleanup/scan").json()["id"])
    j = wait(c, c.post("/api/cleanup/trash").json()["id"])
    assert j["status"] == "done" and j["result"]["trashed"] >= 3
    assert "soft.jpg" in {r["filename"] for r in ctx.db.all("SELECT filename FROM photos")}
