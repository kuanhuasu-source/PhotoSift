"""Retouching many photos at once: the on-device model proposes, and nothing happens to a photo until the user says so."""

from __future__ import annotations

from fastapi.testclient import TestClient

from photosift import notebook, retouch, retouch_batch
from photosift.jobs import Job
from photosift.server import create_app

from .test_seminar import pick
from .test_server import analyse, wait


def job(n=1):
    return Job(n, "retouch_batch", "t")


def brighten(vlm, by: int = 2):
    """Makes the stand-in model ask for a brighter picture and nothing else (or, with 0, for nothing at all)."""
    real = vlm.chat_json
    asked = []

    def chat(system, user, images=None, schema=None, **k):
        asked.append(user)
        d = real(system, user, images, schema, **k)
        if schema and "exposure" in schema.get("properties", {}) and "verdict" not in schema["properties"]:
            d = {**d, **{key: 0 for key in retouch.SIGNED + retouch.UNSIGNED}, "black_white": False, "straighten": False,
                 "crop_left": 0, "crop_top": 0, "crop_right": 100, "crop_bottom": 100, "exposure": by}  # fmt: skip
        return d

    vlm.chat_json = chat
    return asked


def test_proposals_wait_for_the_user_and_never_touch_an_edited_photo(analysed, fakes):
    ctx, _ = analysed
    vlm, prov = fakes
    asked = brighten(vlm)
    ids = pick(ctx, 4)
    mine = {"contrast": 20.0}
    retouch.save_recipe(ctx, ids[0], mine)  # the user's own edit of one of them

    p = retouch_batch.plan(ctx)
    assert (p["photos"], p["waiting"], p["edited"], p["done"]) == (4, 3, 1, 0) and retouch_batch.plan(ctx, "all")["photos"] == 11
    res = retouch_batch.run(ctx, job(), limit=2, rounds=0)
    assert res["looked"] == 2 and res["proposed"] == 2 and res["left"] == 1 and res["failed"] == 0 and prov.calls == []  # free
    assert not any(retouch.EDGES in u for u in asked)  # the question about the edges is only asked when wanted

    got = retouch_batch.listing(ctx)
    assert got["counts"] == {"pending": 2, "applied": 0, "rejected": 0, "none": 0} and len(got["pending"]) == 2
    one = got["pending"][0]
    assert one["words"].startswith("曝光") and one["recipe"]["exposure"] > 0 and not one["crop"]
    assert all(retouch.load(ctx, x["id"])["recipe"] == {} for x in got["pending"])  # proposing changed nothing
    assert retouch.load(ctx, ids[0])["recipe"] == mine and ids[0] not in {x["id"] for x in got["pending"]}

    # taking one makes it the photo's edit; turning one down leaves the photo alone and it is not asked about again
    a, b = (x["id"] for x in got["pending"])
    out = retouch_batch.decide(ctx, [a], "accept")
    assert out["done"] == 1 and retouch.load(ctx, a)["recipe"] == one["recipe"] and out["counts"]["applied"] == 1
    assert retouch_batch.decide(ctx, [b], "reject")["counts"] == {"pending": 0, "applied": 1, "rejected": 1, "none": 0}
    assert retouch.load(ctx, b)["recipe"] == {}
    p = retouch_batch.plan(ctx)
    assert (p["waiting"], p["edited"], p["done"]) == (1, 2, 1)

    # taking one back clears the edit, unless the user has changed it since
    assert retouch_batch.decide(ctx, [a], "revert")["done"] == 1 and retouch.load(ctx, a)["recipe"] == {}
    retouch_batch.decide(ctx, [a], "accept")
    retouch.save_recipe(ctx, a, {**one["recipe"], "contrast": 10.0})
    back = retouch_batch.decide(ctx, [a], "revert")
    assert back["done"] == 0 and back["skipped"] == 1 and retouch.load(ctx, a)["recipe"]["contrast"] == 10.0
    assert back["applied"][0]["unchanged_since"] is False

    # a proposal made before the user edited the photo by hand is not laid over that edit
    rest = retouch_batch.run(ctx, job(2), rounds=0)
    assert rest["looked"] == 1 and rest["left"] == 0
    c = retouch_batch.listing(ctx)["pending"][0]["id"]
    retouch.save_recipe(ctx, c, mine)
    late = retouch_batch.decide(ctx, [c], "accept")
    assert late["done"] == 0 and late["skipped"] == 1 and retouch.load(ctx, c)["recipe"] == mine
    assert retouch_batch.run(ctx, job(3), rounds=0)["looked"] == 0  # nothing is waiting


def test_a_new_notebook_or_the_edges_question_brings_untaken_photos_back(analysed, fakes):
    ctx, _ = analysed
    vlm, _ = fakes
    pick(ctx, 3)
    brighten(vlm, 0)  # the model looks and finds nothing to change
    first = retouch_batch.run(ctx, job(), rounds=0)
    assert first["looked"] == 3 and first["proposed"] == 0 and first["unchanged"] == 3
    assert retouch_batch.listing(ctx)["counts"] == {"pending": 0, "applied": 0, "rejected": 0, "none": 3}
    assert retouch_batch.plan(ctx)["waiting"] == 0 and retouch_batch.run(ctx, job(2), rounds=0)["looked"] == 0

    asked = brighten(vlm)
    assert retouch_batch.plan(ctx, edges=True)["waiting"] == 3  # not yet asked about the edges
    with_edges = retouch_batch.run(ctx, job(3), limit=1, edges=True, rounds=0)
    assert with_edges["looked"] == 1 and all(retouch.EDGES in u for u in asked)
    assert retouch_batch.plan(ctx, edges=True)["waiting"] == 2 and retouch_batch.plan(ctx)["waiting"] == 0  # asked with it covers asked without

    notebook.save(ctx, ["逆光時提亮暗部"], "", "user", None, "retouch")
    p = retouch_batch.plan(ctx)
    assert p["waiting"] == 3 and p["rules"] == 1  # the rules changed: what was not taken can be proposed for again
    again = retouch_batch.run(ctx, job(4), rounds=0)
    assert again["looked"] == 3 and again["with_rules"] == 1 and any("逆光時提亮暗部" in s for s in vlm.systems)


def test_batch_endpoints(ctx, library, fakes):
    vlm, _ = fakes
    brighten(vlm)
    with TestClient(create_app(ctx)) as client:
        client.app_ctx, client.library = ctx, library
        analyse(client)
        ids = pick(ctx, 3)
        state = client.get("/api/retouch-batch").json()
        assert state["plan"]["waiting"] == 3 and state["pending"] == [] and client.get("/api/retouch-batch", params={"scope": "all"}).json()["plan"]["photos"] == 11
        assert client.post("/api/retouch-batch/run", json={"limit": 2, "rounds": 0}).status_code == 200
        res = wait(client)["result"]
        assert res["proposed"] == 2 and res["left"] == 1
        pending = client.get("/api/retouch-batch").json()["pending"]
        assert len(pending) == 2 and {x["id"] for x in pending} <= set(ids)
        small = client.get(f"/api/edit/{pending[0]['id']}/render", params={"r": "{}", "px": 320})
        assert small.status_code == 200 and small.headers["content-type"] == "image/jpeg"
        out = client.post("/api/retouch-batch/decide", json={"ids": [x["id"] for x in pending], "action": "accept"}).json()
        assert out["done"] == 2 and out["counts"]["applied"] == 2 and out["pending"] == []
        assert client.get(f"/api/edit/{pending[0]['id']}").json()["recipe"] == pending[0]["recipe"]
        assert client.post("/api/retouch-batch/decide", json={"ids": [pending[0]["id"]], "action": "revert"}).json()["counts"]["pending"] == 1
        assert client.post("/api/retouch-batch/decide", json={"ids": [1], "action": "delete"}).status_code == 400
