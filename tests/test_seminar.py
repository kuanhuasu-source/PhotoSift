"""The seminar: on-device and external models critique the same photos twice, and the on-device one keeps notes."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from photosift import cloud, config, contest, seminar
from photosift.cloud import CloudError
from photosift.server import create_app

from .conftest import FakeProvider
from .test_server import analyse, wait


def pick(ctx, n: int) -> list[int]:
    alone = "group_id IN (SELECT group_id FROM photos GROUP BY group_id HAVING COUNT(*) = 1)"  # not part of a burst
    ids = [r["id"] for r in ctx.db.all(f"SELECT id FROM photos WHERE error IS NULL AND {alone} ORDER BY id")][:n]
    ctx.db.run(f"UPDATE photos SET flag='pick' WHERE id IN ({','.join('?' * len(ids))})", tuple(ids))
    return ids


def panel(ctx, monkeypatch, *teachers: FakeProvider):
    """A panel of stand-in teachers, told apart by model name."""
    ctx.settings.cloud.panel = [{"provider": "gemini", "access": "api", "model": t.model, "effort": ""} for t in teachers]
    by = {t.model: t for t in teachers}
    monkeypatch.setattr(cloud, "build", lambda s, spec=None: by[spec["model"]])


# ------------------------------------------------------------------ notebook


def test_the_notebook_is_short_and_versioned(ctx):
    assert seminar.knowledge(ctx)["rules"] == [] and seminar.guide(ctx) == ""
    messy = ["1. 先看主體", "- 先看主體", "", "  光線   平淡不超過 5 分 ", "長" * 300, *[f"原則 {i}" for i in range(20)]]
    k = seminar.save_knowledge(ctx, messy, "學到了", "user")
    assert k["rules"][:2] == ["先看主體", "光線 平淡不超過 5 分"]  # numbering and bullets go, duplicates merge
    assert len(k["rules"]) == seminar.MAX_RULES and max(len(r) for r in k["rules"]) <= seminar.RULE_LEN
    assert "先看主體" in seminar.guide(ctx) and seminar.guide(ctx).startswith("\n\n")
    first = k["id"]
    seminar.save_knowledge(ctx, ["只留這一條"], "", "user")
    assert seminar.knowledge(ctx)["rules"] == ["只留這一條"] and [v["active"] for v in seminar.versions(ctx)] == [True, False]
    back = seminar.restore(ctx, first)  # going back only moves the marker: every version stays on file
    assert back["rules"][0] == "先看主體" and back["id"] == first and [v["active"] for v in seminar.versions(ctx)] == [False, True]
    with pytest.raises(KeyError):
        seminar.restore(ctx, 999)
    assert seminar.knowledge(ctx)["id"] == first  # a version that does not exist changes nothing
    assert seminar.restore(ctx, None)["rules"] == [] and seminar.guide(ctx) == ""  # back to before there was a notebook
    seminar.restore(ctx, first)
    seminar.save_knowledge(ctx, [], "", "user")  # emptied by hand: nothing is put in front of the model any more
    assert seminar.guide(ctx) == "" and len(seminar.versions(ctx)) == 3


def test_agreement_figures():
    def e(overall, other=5):
        return {"scores": {k: (overall if k == "overall" else other) for k, _ in seminar.DIMS}}

    same = seminar.agreement([(e(3), e(3)), (e(5), e(5)), (e(8), e(8))])
    assert same["rank"] == 1.0 and same["gap"] == 0 and same["bias"]["overall"] == 0
    high = seminar.agreement([(e(5, 7), e(3)), (e(7, 7), e(5)), (e(10, 7), e(8))])  # same order, two points generous
    assert high["rank"] == 1.0 and high["gap"] == 2.0 and high["bias"]["overall"] == 2.0 and high["bias"]["color"] == 2.0
    assert seminar.agreement([(e(3), e(8)), (e(5), e(5)), (e(8), e(3))])["rank"] == -1.0
    assert seminar.agreement([])["rank"] is None
    assert seminar._verdict({"gap": 2.0, "rank": 0.2}, {"gap": 1.2, "rank": 0.5}) == "better"
    assert seminar._verdict({"gap": 1.0, "rank": 0.6}, {"gap": 1.6, "rank": 0.3}) == "worse"
    assert seminar._verdict({"gap": 1.0, "rank": 0.6}, {"gap": 1.05, "rank": 0.62}) == "same"  # small moves are noise


# --------------------------------------------------------------- one teacher


def test_a_seminar_follows_the_protocol(analysed, fakes, monkeypatch):
    ctx, _ = analysed
    vlm, prov = fakes
    ids = pick(ctx, 5)
    out = seminar.outgoing(ctx)
    assert out["photo_ids"] and set(out["photo_ids"]) <= set(ids) and out["picks"] == 5
    assert len(out["teachers"]) == 1 and out["teachers"][0]["label"] == "評審甲"
    assert out["teachers"][0]["ready"] is False and not out["teachers"][0]["lead"] and out["est_tokens"] == 0  # no key stored in this test
    monkeypatch.setenv("GEMINI_API_KEY", "k")  # an environment variable, so no real keychain is touched
    out = seminar.outgoing(ctx)
    assert out["teachers"][0]["ready"] and out["teachers"][0]["lead"] and out["est_tokens"] > 0
    k = len(out["photo_ids"])

    steps = []
    res = seminar.run(ctx, progress=lambda done, total, msg: steps.append((done, total, msg)))
    assert res["photos"] == k and res["teachers"] == 1 and res["dropped"] == 0 and res["written_by"] == "local"
    assert steps[-1][0] == steps[-1][1] and [s[0] for s in steps] == sorted(s[0] for s in steps)

    # the external model: photos alone; then the small model's first round; then, without photos, its second round
    r1, r2, advice = prov.calls
    assert r1["images"] == k and "小模型" not in r1["text"] and "比賽" not in r1["text"].replace("不考慮任何比賽", "")
    assert r2["images"] == 1 and "小模型的第一輪" in r2["text"] and "你的第一輪" in r2["text"] and "stance" in r2["text"]
    assert advice["images"] == 0 and "它的第二輪" in advice["text"] and "對對方的評價" in advice["text"]
    purposes = [r["purpose"] for r in ctx.db.all("SELECT purpose FROM cloud_calls ORDER BY id")]
    assert purposes == ["seminar_r1", "seminar_r2", "seminar_advice"]
    assert res["tokens"] == ctx.db.val("SELECT SUM(input_tokens + output_tokens) FROM cloud_calls")

    # the on-device model: alone, then having read the teacher, then the notebook, then alone again
    assert vlm.calls == k * 3 + 1
    s = seminar.get(ctx, res["id"])
    one = s["photos"][str(s["photo_ids"][0])]
    assert set(one) >= {"local1", "local2", "local3", "t", "panel1", "panel2"} and one["local2"]["stance"] == "同意"
    assert one["t"]["0"]["r2"]["stance"] == "部分同意" and one["t"]["0"]["r2"]["scores"]["overall"] == one["t"]["0"]["r1"]["scores"]["overall"] + 1
    assert one["panel1"] == {k_: float(v) for k_, v in one["t"]["0"]["r1"]["scores"].items()}  # one teacher: the panel is that teacher
    assert s["r1"]["n"] == k and s["r1"]["gap"] is not None and set(s["r1"]["bias"]) == {d for d, _ in seminar.DIMS}
    t = s["teachers"][0]
    assert t["lead"] and t["error"] is None and t["calls"] == 3 and t["peers"] is None and t["moved"] == 1.0
    assert t["lo"] <= t["mean"] <= t["hi"] and t["local"]["n"] == k

    # the advice is tidied, and the notebook is the on-device model's own wording of it
    assert s["advice"]["rules"][0] == "先找出主體，主體不明確的照片整體不超過 5 分" and len(s["advice"]["rules"]) == 3
    assert max(len(r) for r in s["advice"]["rules"]) <= seminar.RULE_LEN and s["advice"]["habits"][0]["pattern"] == "分數缺乏鑑別度"
    now = seminar.knowledge(ctx)
    assert now["seminar_id"] == res["id"] and now["source"] == "seminar" and now["rules"] == s["rules_after"] and len(now["rules"]) == 2
    assert s["rules_before"] == [] and s["reflection"].startswith("測試文字")
    assert s["retest"]["verdict"] == "same" and s["retest"]["after"]["n"] == k and s["adopted"] and res["adopted"]
    assert s["knowledge_before"] is None and s["knowledge_after"] == now["id"]

    # from now on the notebook is in front of the on-device model: the retest, a contest's first cut, the next seminar
    guide = seminar.guide(ctx)
    assert guide and guide in vlm.systems[-1] and guide not in vlm.systems[0]
    c = {"id": 1, "rubric": {"judge_brief": "評審須知", "criteria": []}, "brief": {"theme": "旅途"}, "calibration": {"notes": "技術打嚴一點"}}
    system, _ = contest.local_prompt(c, ctx)
    assert guide in system and system.index(guide) < system.index("技術打嚴一點")  # general principles first, this contest's notes after
    assert seminar.guide(ctx) not in contest.local_prompt(c, None)[0]

    o = seminar.overview(ctx)
    assert len(o["sessions"]) == 1 and o["sessions"][0]["had_rules"] == 0 and o["knowledge"]["rules"] == now["rules"]
    vlm.systems.clear()
    again = seminar.run(ctx)
    assert guide in vlm.systems[0]  # the next seminar's first round is the exam
    assert seminar.overview(ctx)["sessions"][1]["had_rules"] == 2 and seminar.get(ctx, again["id"])["rules_before"] == now["rules"]


def test_photos_come_from_the_users_picks(analysed, fakes):
    ctx, _ = analysed
    with pytest.raises(ValueError, match="至少要兩張"):
        seminar.run(ctx)
    burst = [r["id"] for r in ctx.db.all(
        "SELECT id FROM photos WHERE group_id IN (SELECT group_id FROM photos GROUP BY group_id HAVING COUNT(*) > 1) ORDER BY id")]
    assert len(burst) == 3
    ctx.db.run(f"UPDATE photos SET flag='pick' WHERE id IN ({','.join('?' * len(burst))})", tuple(burst))
    singles = pick(ctx, 4)
    got = seminar.candidates(ctx, 12)
    assert len([i for i in got if i in burst]) == 1 and len(got) == 5  # three frames of one burst count once
    first = seminar.run(ctx, n=2)
    used = seminar.get(ctx, first["id"])["photo_ids"]
    assert not set(seminar.candidates(ctx, 2)) & set(used)  # ones not yet discussed come first
    explicit = seminar.run(ctx, photo_ids=[singles[0], singles[1], singles[0], 99999])
    assert seminar.get(ctx, explicit["id"])["photo_ids"] == singles[:2]


def test_the_notebook_survives_a_model_that_writes_nothing(analysed, fakes, monkeypatch):
    ctx, _ = analysed
    vlm, _ = fakes
    pick(ctx, 3)
    seminar.save_knowledge(ctx, ["舊的原則"], "", "user")
    real = vlm.chat_json
    monkeypatch.setattr(vlm, "chat_json", lambda system, user, images=None, schema=None, **k: (
        {"reflection": "", "rules": []} if "reflection" in schema["properties"] else real(system, user, images, schema, **k)))  # fmt: skip
    res = seminar.run(ctx)
    assert res["written_by"] == "teacher"
    rules = seminar.knowledge(ctx)["rules"]
    assert rules[-1] == "舊的原則" and len(rules) == 4 and seminar.knowledge(ctx)["source"] == "teacher"  # the advice as given, old ones kept


def test_a_notebook_that_makes_it_worse_is_not_put_to_use(analysed, fakes, monkeypatch):
    ctx, _ = analysed
    vlm, _ = fakes
    pick(ctx, 4)
    old = seminar.save_knowledge(ctx, ["原本的原則"], "", "user")
    real = vlm.chat_json

    def harsh_after_notes(system, user, images=None, schema=None, **k):
        d = real(system, user, images, schema, **k)
        if "測試文字" in system and "overall" in d:  # the new notebook is in the prompt: it now marks everything down hard
            d = {**d, **{dim: 1 for dim, _ in seminar.DIMS}}
        return d

    monkeypatch.setattr(vlm, "chat_json", harsh_after_notes)
    res = seminar.run(ctx)
    s = seminar.get(ctx, res["id"])
    assert res["verdict"] == "worse" and res["adopted"] is False and s["adopted"] is False
    assert s["retest"]["after"]["gap"] > s["retest"]["before"]["gap"]
    assert seminar.knowledge(ctx)["id"] == old["id"] and seminar.guide(ctx).endswith("原本的原則")  # still judging by the old notebook
    kept = [v for v in seminar.versions(ctx) if v["id"] == s["knowledge_after"]][0]
    assert kept["active"] is False and kept["rules"] == s["rules_after"] and kept["seminar_id"] == res["id"]  # on file, to adopt by hand
    assert seminar.overview(ctx)["sessions"][0]["adopted"] is False
    assert seminar.restore(ctx, s["knowledge_after"])["rules"] == s["rules_after"]


def test_one_bad_local_answer_does_not_waste_the_seminar(analysed, fakes, monkeypatch):
    from photosift import local_vlm

    ctx, _ = analysed
    vlm, prov = fakes
    pick(ctx, 4)
    real, n = vlm.chat_json, {"k": 0}

    def flaky(system, user, images=None, schema=None, **k):
        n["k"] += 1
        if n["k"] in (2, 6, 11):  # one photo in the first round, one in the second, one in the retest
            raise local_vlm.LocalModelError("沒有回應")
        return real(system, user, images, schema, **k)

    monkeypatch.setattr(vlm, "chat_json", flaky)
    res = seminar.run(ctx)
    s = seminar.get(ctx, res["id"])
    assert res["photos"] == 3 and prov.calls[0]["images"] == 3  # the photo it could not judge was never sent out
    stuck = [p for p in s["photos"].values() if "沒有回應" in p["local2"]["changed"]]
    assert len(stuck) == 1 and stuck[0]["local2"]["scores"] == stuck[0]["local1"]["scores"]
    assert s["retest"] is None and res["verdict"] is None and seminar.knowledge(ctx)["rules"]  # notebook kept, retest skipped

    monkeypatch.setattr(vlm, "chat_json", lambda *a, **k: (_ for _ in ()).throw(local_vlm.LocalModelError("連不上")))
    calls = len(prov.calls)
    with pytest.raises(local_vlm.LocalModelError):
        seminar.run(ctx)
    assert len(prov.calls) == calls  # the model is not there: nothing was sent to anyone


# -------------------------------------------------------------------- a panel


def test_a_panel_of_teachers_reads_each_other(analysed, fakes, monkeypatch):
    ctx, _ = analysed
    vlm, _ = fakes
    pick(ctx, 5)
    a, b, c = FakeProvider("strict"), FakeProvider("generous", bias=3), FakeProvider("offline", fail="always")
    panel(ctx, monkeypatch, a, c, b)
    assert [t["label"] for t in seminar.outgoing(ctx)["teachers"]] == ["評審甲", "評審乙", "評審丙"]
    res = seminar.run(ctx)
    assert res["teachers"] == 2 and res["dropped"] == 1  # one could not be reached; the seminar went on
    s = seminar.get(ctx, res["id"])
    strict, offline, generous = s["teachers"]
    assert offline["error"] == "這位評審連不上" and offline["calls"] == 0 and offline["peers"] is None and offline["mean"] is None
    assert strict["lead"] and not generous["lead"] and len(a.calls) == 3 and len(b.calls) == 2  # only the lead writes the advice
    assert strict["peers"]["rank"] > 0.9 and strict["peers"]["bias"]["overall"] < 0 < generous["peers"]["bias"]["overall"]
    assert generous["mean"] > strict["mean"] and strict["name"] == "Gemini・strict"

    # round 2: each teacher is shown the small model and the other teacher, by letter, never by vendor
    r2 = a.calls[1]["text"]
    assert "小模型的第一輪" in r2 and "評審丙的第一輪" in r2 and "generous 對" in r2 and "評審乙" not in r2 and "另外 1 位評審" in r2
    assert "Gemini" not in r2
    # the on-device model was shown both, and the panel's view is their mean
    one = s["photos"][str(s["photo_ids"][0])]
    assert set(one["t"]) == {"0", "2"}
    assert one["panel1"]["overall"] == (one["t"]["0"]["r1"]["scores"]["overall"] + one["t"]["2"]["r1"]["scores"]["overall"]) / 2
    assert "評審團的平均" in a.calls[2]["text"] and "另外 1 位評審" in a.calls[2]["text"]
    assert s["local"]["model"] == "fake-vlm" and seminar.overview(ctx)["sessions"][0]["teachers"] == ["Gemini・strict", "Gemini・generous"]
    usage = ctx.db.all("SELECT purpose, COUNT(*) n FROM cloud_calls GROUP BY purpose ORDER BY purpose")
    assert [(r["purpose"], r["n"]) for r in usage] == [("seminar_advice", 1), ("seminar_r1", 2), ("seminar_r2", 2)]


def test_the_advice_passes_to_the_next_teacher(analysed, fakes, monkeypatch):
    ctx, _ = analysed
    pick(ctx, 4)
    lead, second = FakeProvider("lead", fail="round2"), FakeProvider("second")
    panel(ctx, monkeypatch, lead, second)
    res = seminar.run(ctx)
    s = seminar.get(ctx, res["id"])
    assert res["teachers"] == 1 and s["teachers"][0]["error"] and s["teachers"][1]["lead"] and s["model"] == "second"
    assert set(s["photos"][str(s["photo_ids"][0])]["panel2"]) == {d for d, _ in seminar.DIMS}

    # a teacher who skips most of the photos is left out; nobody left means the seminar stops with the reasons
    panel(ctx, monkeypatch, FakeProvider("lazy", cover=1), FakeProvider("gone", fail="always"))
    before = ctx.db.val("SELECT COUNT(*) FROM seminars")
    with pytest.raises(CloudError, match="沒有任何一個外部模型完成評價.*lazy.*沒有評完.*gone.*連不上"):
        seminar.run(ctx)
    assert ctx.db.val("SELECT COUNT(*) FROM seminars") == before


def test_a_cancelled_seminar_leaves_nothing_behind(analysed, fakes):
    ctx, _ = analysed
    pick(ctx, 3)
    seen = []
    res = seminar.run(ctx, progress=lambda *a: seen.append(a), cancelled=lambda: len(seen) >= 4)
    assert res == {"cancelled": True} and ctx.db.val("SELECT COUNT(*) FROM seminars") == 0 and seminar.knowledge(ctx)["rules"] == []


# ------------------------------------------------------------ specs and effort


def test_specs_fill_in_from_settings():
    s = config.Settings()
    s.cloud.models["claude"], s.cloud.efforts["claude"] = "claude-opus-5-5", "high"
    assert cloud.spec_of(s, {"provider": "claude"}) == {"provider": "claude", "access": "api", "model": "claude-opus-5-5", "effort": "high"}
    assert cloud.spec_of(s, {"provider": "claude", "effort": ""})["effort"] == ""  # an explicit "vendor default" wins
    assert cloud.spec_of(s, {"provider": "gemini", "effort": "max"})["effort"] == ""  # a level this vendor does not have
    assert cloud.spec_of(s, {"provider": "gemini", "access": "cli", "effort": "high"}) == {"provider": "gemini", "access": "cli", "model": "", "effort": ""}
    assert cloud.spec_of(s)["provider"] == s.cloud.provider
    with pytest.raises(CloudError):
        cloud.spec_of(s, {"provider": "nope"})
    assert cloud.describe({"provider": "openai", "access": "cli", "model": "", "effort": "high"}) == "GPT・預設模型・命令列・effort high"

    assert cloud.panel_specs(s) == [cloud.spec_of(s)]  # no panel: the provider in use
    same = {"provider": "gemini", "model": "gemini-4-argon", "effort": "low"}
    s.cloud.panel = [same, dict(same), {"provider": "bogus"}, "junk", *[{"provider": "gemini", "model": f"m{i}"} for i in range(6)]]
    specs = cloud.panel_specs(s)
    assert len(specs) == cloud.MAX_PANEL and specs[0]["effort"] == "low" and specs[1]["model"] == "m0"
    assert set(cloud.SUGGESTED) == {"as_of", *cloud.PROVIDERS}
    for (name, access), levels in cloud.EFFORTS.items():
        assert access in cloud.ACCESS[name] and (not levels or cloud.SUGGESTED[name]["effort"] in levels)
    # every way of reaching a provider has effort levels (maybe none) and a list of models to offer
    ways = {(name, access) for name, accesses in cloud.ACCESS.items() for access in accesses}
    assert set(cloud.EFFORTS) == ways == set(cloud.MODELS) and all(len(v) >= 3 for v in cloud.MODELS.values())
    for name in cloud.PROVIDERS:  # the suggestions are among the candidates offered for the API
        offered = [m for m, _ in cloud.MODELS[(name, "api")]]
        assert cloud.SUGGESTED[name]["model"] == offered[0] and cloud.SUGGESTED[name]["saver"] in offered


def test_effort_reaches_each_vendor(monkeypatch):
    sent = {}
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"], "additionalProperties": False}

    from photosift.cloud import gemini, openai

    def post(url, body, headers, label, **k):
        sent[label] = body
        if label == "GPT":
            return {"choices": [{"message": {"content": '{"ok": true}'}, "finish_reason": "stop"}], "usage": {}}
        return {"candidates": [{"content": {"parts": [{"text": '{"ok": true}'}]}, "finishReason": "STOP"}], "usageMetadata": {}}

    monkeypatch.setattr(openai, "post_json", post)
    monkeypatch.setattr(gemini, "post_json", post)
    s = config.Settings()
    monkeypatch.setattr(config, "get_api_key", lambda name: "k")
    cloud.build(s, {"provider": "openai", "model": "gpt-x", "effort": "xhigh"}).generate(system="s", parts=["x"], schema=schema)
    assert sent["GPT"]["reasoning_effort"] == "xhigh"
    cloud.build(s, {"provider": "openai", "model": "gpt-x", "effort": ""}).generate(system="s", parts=["x"], schema=schema)
    assert "reasoning_effort" not in sent["GPT"]  # empty leaves the vendor's default alone
    cloud.build(s, {"provider": "gemini", "model": "g", "effort": "low"}).generate(system="s", parts=["x"], schema=schema)
    assert sent["Gemini"]["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "low"}
    cloud.build(s, {"provider": "gemini", "model": "g", "effort": ""}).generate(system="s", parts=["x"], schema=schema)
    assert "thinkingConfig" not in sent["Gemini"]["generationConfig"]

    claude = cloud.build(s, {"provider": "claude", "model": "claude-sonnet-5-5", "effort": "high"})

    class Messages:
        def create(self, **kw):
            sent["claude"] = kw
            raise RuntimeError("stop here")

    monkeypatch.setattr(claude.client, "messages", Messages())
    monkeypatch.setattr(claude.client.beta, "messages", Messages())
    with pytest.raises(RuntimeError):
        claude.generate(system="s", parts=["x"], schema=schema)
    assert sent["claude"]["output_config"] == {"format": {"type": "json_schema", "schema": schema}, "effort": "high"}


# --------------------------------------------------------------------- server


@pytest.fixture
def client(ctx, library, fakes):
    app = create_app(ctx)
    with TestClient(app) as c:
        c.app_ctx, c.library = ctx, library
        yield c


def test_seminar_over_http(client):
    analyse(client)
    ctx = client.app_ctx
    o = client.get("/api/seminar").json()
    assert o["sessions"] == [] and o["knowledge"]["rules"] == [] and o["outgoing"]["photo_ids"] == [] and o["picks"] == 0
    assert client.post("/api/seminar/run", json={}).status_code == 200
    j = wait(client)
    assert j["status"] == "error" and "至少要兩張" in j["error"]
    pick(ctx, 4)
    o = client.get("/api/seminar", params={"n": 3}).json()
    assert len(o["outgoing"]["photo_ids"]) == 3 and o["outgoing"]["teachers"][0]["name"]
    client.post("/api/seminar/run", json={"n": 3})
    j = wait(client)
    assert j["status"] == "done" and j["result"]["photos"] == 3 and j["result"]["rules"] == 2
    s = client.get(f"/api/seminar/{j['result']['id']}").json()
    assert s["advice"]["summary"] and len(s["photos"]) == 3 and s["dims"][0] == ["composition", "構圖"]
    assert client.get("/api/seminar/999").status_code == 404

    k = client.put("/api/seminar/knowledge", json={"rules": ["我自己加的原則", "我自己加的原則"]}).json()
    assert k["rules"] == ["我自己加的原則"] and k["source"] == "user"
    o = client.get("/api/seminar").json()
    assert [v["source"] for v in o["versions"]] == ["user", "seminar"] and o["sessions"][0]["teachers"]
    back = client.post(f"/api/seminar/knowledge/{o['versions'][1]['id']}/restore").json()
    assert len(back["rules"]) == 2 and client.post("/api/seminar/knowledge/999/restore").status_code == 404
    assert client.post("/api/seminar/knowledge/0/restore").json()["rules"] == []  # 0: back to having no notebook
    assert len(client.get("/api/seminar").json()["versions"]) == 2  # nothing was lost by going back
    client.post(f"/api/seminar/knowledge/{o['versions'][1]['id']}/restore")

    st = client.get("/api/settings").json()
    assert st["efforts"]["claude/api"][-1] == "max" and st["efforts"]["gemini/cli"] == [] and st["suggested"]["as_of"]
    assert st["models"]["claude/api"][0] == {"id": "claude-opus-5-5", "note": "建議：判斷力和價格的平衡"} and "gemini/agy" in st["models"]
    assert client.get("/api/models/cloud/gemini", params={"access": "agy"}).json() == {"models": ["fake-cloud"]}  # asked of the provider itself
    assert st["panel"][0]["name"] and st["cli_capable"] == ["claude", "openai", "gemini"]
    body = st["settings"]
    body["cloud"]["panel"] = [{"provider": "gemini", "access": "api", "model": "gemini-4-argon", "effort": "medium"},
                              {"provider": "claude", "access": "cli", "model": "", "effort": "high"}]  # fmt: skip
    assert client.put("/api/settings", json=body).status_code == 200
    assert [p["name"] for p in client.get("/api/settings").json()["panel"]] == ["Gemini・gemini-4-argon・effort medium", "Claude・預設模型・命令列・effort high"]
    assert json.dumps(client.get("/api/seminar").json()["outgoing"]["teachers"][1]["label"], ensure_ascii=False) == '"評審乙"'
