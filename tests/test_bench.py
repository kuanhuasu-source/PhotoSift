"""Choosing an on-device model: every candidate does the same work on the same photos, the panel judges it blind."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from photosift import bench, local_vlm, notebook, seminar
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
    sc = e["scores"]["annotate"]["arms"]
    assert sc[0]["model"] == "big:31b" and sc[0]["vs_top"] == "top" and sc[0]["lo"] <= sc[0]["score"] <= sc[0]["hi"]
    assert sc[1]["model"] == "small:4b" and sc[1]["score"] < sc[0]["score"] and sc[1]["vs_top"] in ("worse", "tie")
    assert set(e["scores"]) == {"annotate", "judge", "retouch"} and all(0 <= a["score"] <= 100 for r in e["scores"].values() for a in r["arms"])
    assert e["speed"]["small:4b"]["annotate"]["per_hour"] > 0 and e["memory"]["models"]
    assert "0～100" in advice["text"]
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
    assert got["model"] == "c" and got["tied"] and not got["for_speed"]  # a fails too often; c is on top, and b is no faster
    rows.append({"model": "c", "variant": "notes", "judge": {"rank": 0.64, "gap": 1.0, "sec": 4.3, "failed": 0, "n": 8}})
    assert bench.best(rows, ["judge"])["judge"]["variant"] == "notes"  # between one model's settings, the better one, though a little slower


def test_a_tied_model_must_be_clearly_faster_to_win():
    def rows(fast_sec):
        return [{"model": "top", "variant": "plain", "judge": {"rank": 0.64, "gap": 1.0, "sec": 4.0, "failed": 0, "n": 8}},
                {"model": "quick", "variant": "plain", "judge": {"rank": 0.62, "gap": 1.0, "sec": fast_sec, "failed": 0, "n": 8}}]  # fmt: skip

    assert bench.best(rows(3.5), ["judge"])["judge"]["model"] == "top"  # 12% faster: not worth it
    got = bench.best(rows(3.0), ["judge"])["judge"]  # 25% faster: it is
    assert got["model"] == "quick" and got["for_speed"] and got["speedup"] == 1.33
    assert bench.best(rows(6.0), ["judge"])["judge"]["model"] == "top"
    # with measured scores, only models the top one can't be told apart from are considered
    arms = lambda vs: {"judge": {"arms": [{"model": "top", "variant": "plain", "score": 80, "vs_top": "top"},  # noqa: E731
                                          {"model": "quick", "variant": "plain", "score": 74, "vs_top": vs}]}}  # fmt: skip
    assert bench.best(rows(1.0), ["judge"], arms("tie"))["judge"]["model"] == "quick"
    assert bench.best(rows(1.0), ["judge"], arms("worse"))["judge"]["model"] == "top"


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
        assert client.post("/api/bench/apply", json={"annotator": "big:31b", "judge": "small:4b"}).json() == {"annotator": "big:31b", "judge": "small:4b", "notebooks": []}
        assert ctx.settings.local.model == "big:31b"
        assert client.post("/api/bench/apply", json={"judge": "nope"}).status_code == 400


def test_scores_tell_models_apart_only_beyond_the_noise():
    ids = list(range(1, 21))
    runs = {m: {"plain": {pid: {"annotate": {"sec": 2.0}} for pid in ids}} for m in ("good", "same", "poor")}
    r = lambda pid, acc: {"pid": pid, "accuracy": acc, "detail": 3, "invented": False, "note": ""}  # noqa: E731
    ratings = {("good", "plain"): [r(p, 5 if p % 4 else 4) for p in ids], ("same", "plain"): [r(p, 5 if p % 3 else 4) for p in ids],
               ("poor", "plain"): [r(p, 2) for p in ids]}  # fmt: skip
    got = {a["model"]: a for a in bench.metrics(runs, {}, ratings, {}, ids, ["annotate"])["annotate"]["arms"]}
    assert got["good"]["vs_top"] == "top" and got["same"]["vs_top"] == "tie" and got["poor"]["vs_top"] == "worse"
    assert got["poor"]["hi"] < got["good"]["lo"]
    invented = {("x", "plain"): [{**r(p, 5), "invented": True} for p in ids]}
    runs["x"] = {"plain": runs["good"]["plain"]}
    assert bench.metrics(runs, {}, {**ratings, **invented}, {}, ids, ["annotate"])["annotate"]["arms"][0]["model"] != "x"  # inventing costs 30


def test_notebook_effect_and_setup_flow(analysed, two):
    ctx, _ = analysed
    vlm, prov, _ = two
    f = bench.flow(ctx)
    assert f["now"] == "baseline" and [s["key"] for s in f["steps"]] == ["baseline", "choose", "judge_notes", "retouch_notes", "verify", "library"]
    first = bench.run(ctx, ["small:4b", "big:31b"], bench.pick(ctx, 6), roles=["annotate", "judge"])
    f = bench.flow(ctx)
    assert f["steps"][0]["status"] == "done" and f["last"] == first["id"] and len(f["last_photos"]) == 6
    assert f["now"] == "choose"  # the evaluation picked big:31b to annotate; small:4b is still in use
    bench.apply(ctx, "big:31b", "small:4b")
    assert bench.flow(ctx)["now"] == "judge_notes"

    seminar.save_knowledge(ctx, ["主體要清楚"], "", "user")
    assert notebook.current(ctx, "judge")["model"] == "small:4b"  # remembers whose lessons these were
    verify = next(s for s in bench.flow(ctx)["steps"] if s["key"] == "verify")
    assert verify["status"] == "todo" and verify["action"] == "rerun"
    bench.run(ctx, ["small:4b", "big:31b"], f["last_photos"], roles=["annotate", "judge"])
    f = bench.flow(ctx)
    verify = next(s for s in f["steps"] if s["key"] == "verify")
    assert verify["status"] == "done" and "筆記的效果" in verify["detail"]
    e = bench.get(ctx, f["check"])
    assert e["photo_ids"] == f["last_photos"] and e["notebooks"]["judge"]["rules"] == 1
    assert {n["model"] for n in e["scores"]["judge"]["notes"]} == {"small:4b", "big:31b"}
    assert all(n["verdict"] in ("helps", "hurts", "unclear") and n["lo"] <= n["diff"] <= n["hi"] for n in e["scores"]["judge"]["notes"])
    st = f["settings"]
    assert st["annotator"] == "big:31b" and st["judge"] == "small:4b" and st["notebooks"]["judge"]["rules"] == 1
    assert st["proof"]["annotate"]["model"] == "big:31b" and st["memory"]["need_gb"] == round((20.0 + 3.3) * 1.2, 1)


def test_switching_models_can_bring_their_own_notebook(analysed, two):
    ctx, _ = analysed
    bench.apply(ctx, judge="big:31b")
    seminar.save_knowledge(ctx, ["大模型的原則"], "", "seminar")
    bench.apply(ctx, judge="small:4b")
    seminar.save_knowledge(ctx, ["小模型的原則"], "", "seminar")
    assert bench.apply(ctx, judge="big:31b")["notebooks"] == []  # by default the notebook in use stays
    assert notebook.current(ctx, "judge")["rules"][0]["text"] == "小模型的原則"
    assert bench.flow(ctx)["settings"]["notebooks"]["judge"]["own"] is not None
    assert bench.apply(ctx, judge="big:31b", notebooks=True)["notebooks"] == ["judge"]
    assert notebook.current(ctx, "judge")["rules"][0]["text"] == "大模型的原則"
