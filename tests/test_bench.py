"""Choosing an on-device model: every candidate does the same work on the same photos, the panel judges it blind."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from photosift import bench, local_vlm, seminar
from photosift.server import create_app

from .test_server import wait


@pytest.fixture
def two(monkeypatch, fakes):
    """Two installed models that see; one of them writes longer, better descriptions."""
    vlm, prov = fakes
    models = [{"name": "small:4b", "vision": True, "size_gb": 3.3}, {"name": "big:31b", "vision": True, "size_gb": 20.0}]
    monkeypatch.setattr(bench, "candidates", lambda ctx: {"models": models, "error": None, "annotator": "small:4b", "judge": "small:4b"})
    used = []
    real_annotate = local_vlm.annotate

    def annotate(v, image, guide=""):
        a = real_annotate(v, image, guide)
        name = used[-1]
        a["caption"] = "畫面有一座寺院和石板路，遠處有山與雲" if name == "big:31b" else "照片"
        return a

    monkeypatch.setattr(local_vlm, "annotate", annotate)
    real_vlm = bench._vlm

    def pick_model(ctx, name):
        used.append(name)
        return real_vlm(ctx, name)

    monkeypatch.setattr(bench, "_vlm", pick_model)
    return vlm, prov, used


def test_photos_are_a_spread_of_the_library(analysed):
    ctx, _ = analysed
    ids = bench.pick(ctx, 6)
    assert len(ids) == len(set(ids)) == 6
    cats = [ctx.db.val("SELECT category FROM photos WHERE id=?", (i,)) for i in ids]
    assert len(set(cats)) >= min(2, len(set(r["category"] for r in ctx.db.all("SELECT category FROM photos WHERE is_best=1"))))


def test_every_model_is_measured_and_judged_blind(analysed, two):
    ctx, _ = analysed
    vlm, prov, used = two
    out = bench.outgoing(ctx, ["small:4b", "big:31b"], bench.pick(ctx, 8))
    assert out["est_tokens"] > 0 and out["variants"] == ["plain"] and prov.calls == []  # no notebook yet: nothing to compare with it
    res = bench.run(ctx, ["small:4b", "big:31b"], bench.pick(ctx, 8))
    e = bench.get(ctx, res["id"])
    assert [(r["model"], r["variant"]) for r in e["rows"]] == [("small:4b", "plain"), ("big:31b", "plain")]
    assert set(used) == {"small:4b", "big:31b"}

    purposes = [r["purpose"] for r in ctx.db.all("SELECT purpose FROM cloud_calls ORDER BY id")]
    assert purposes[0] == "bench_reference" and "bench_captions" in purposes and "bench_edits" in purposes and purposes[-1] == "bench_advice"
    rate = next(c for c in prov.calls if "ratings" in str(c["props"]) or c["props"] == ["photos"])
    assert "small:4b" not in rate["text"] and "big:31b" not in rate["text"]  # descriptions under letters only
    advice = prov.calls[-1]
    assert advice["images"] == 0 and "big:31b" in advice["text"]  # the recommendation is written from the numbers

    small, big = e["rows"]
    assert big["annotate"]["accuracy"] > small["annotate"]["accuracy"] and e["picks"]["annotate"]["model"] == "big:31b"
    assert small["judge"]["n"] == 8 and small["judge"]["rank"] is not None and e["reference_n"] == 8
    assert small["retouch"]["n"] == 8 and small["retouch"]["judged"] > 0 and small["size_gb"] == 3.3
    assert e["advice"]["annotator"] == "big:31b" and e["advice"]["judge"] is None  # a name that is not one of the candidates is dropped
    assert bench.history(ctx)[0]["id"] == res["id"]


def test_with_a_notebook_both_settings_are_tried(analysed, two):
    ctx, _ = analysed
    vlm, prov, _ = two
    seminar.save_knowledge(ctx, ["主體要清楚"], "", "user")
    res = bench.run(ctx, ["small:4b"], bench.pick(ctx, 4), roles=["judge"])
    e = bench.get(ctx, res["id"])
    assert [r["variant"] for r in e["rows"]] == ["plain", "notes"] and "annotate" not in e["rows"][0]
    assert sum("主體要清楚" in s for s in vlm.systems) == 4  # the notebook only where asked for
    with pytest.raises(ValueError, match="沒有安裝"):
        bench.run(ctx, ["nope:1b"], bench.pick(ctx, 4))
    with pytest.raises(ValueError):
        bench.run(ctx, [], bench.pick(ctx, 4))


def test_unusable_answers_rule_a_model_out():
    rows = [{"model": "a", "variant": "plain", "judge": {"rank": 0.9, "gap": 1.0, "sec": 2.0, "failed": 3, "n": 8}},
            {"model": "b", "variant": "plain", "judge": {"rank": 0.6, "gap": 1.0, "sec": 9.0, "failed": 0, "n": 8}},
            {"model": "c", "variant": "plain", "judge": {"rank": 0.62, "gap": 1.0, "sec": 4.0, "failed": 0, "n": 8}}]
    got = bench.best(rows, ["judge"])["judge"]
    assert got["model"] == "c" and got["tied"]  # a fails too often; b and c are within a hair, and c is faster
    rows.append({"model": "c", "variant": "notes", "judge": {"rank": 0.64, "gap": 1.0, "sec": 4.3, "failed": 0, "n": 8}})
    assert bench.best(rows, ["judge"])["judge"]["variant"] == "notes"  # between one model's settings, the better one, though a little slower


def test_bench_over_http(analysed, two):
    ctx, _ = analysed
    with TestClient(create_app(ctx)) as client:
        s = client.get("/api/bench").json()
        assert len(s["models"]) == 2 and s["default_photos"] == 24
        out = client.post("/api/bench/outgoing", json={"models": ["small:4b", "big:31b"], "n": 6}).json()
        assert len(out["photo_ids"]) == 6
        assert client.post("/api/bench/run", json={"models": ["small:4b", "big:31b"], "n": 6, "roles": ["annotate", "judge"]}).status_code == 200
        done = wait(client)
        assert done["status"] == "done", done
        eid = done["result"]["id"]
        assert client.get(f"/api/bench/{eid}").json()["picks"]["annotate"]["model"] == "big:31b"
        assert client.post("/api/bench/apply", json={"annotator": "big:31b", "judge": "small:4b"}).json() == {"annotator": "big:31b", "judge": "small:4b"}
        assert ctx.settings.local.model == "big:31b"
        assert client.post("/api/bench/apply", json={"judge": "nope"}).status_code == 400
