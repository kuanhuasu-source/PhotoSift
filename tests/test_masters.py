"""The masters collection: other photographers' work with expert commentary, found, checked, kept by the user, and studied."""

from __future__ import annotations

import io

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from photosift import masters, notebook, seminar
from photosift.cloud import CloudError
from photosift.server import create_app

from .test_seminar import pick
from .test_server import analyse, wait

WIKITEXT = """===[[:File:Falls.jpg]]===
{{FPC|Falls.jpg}} Created and uploaded by [[User:Ann|Ann]] - nominated by [[User:Bo|Bo]] 10:12, 3 May 2024 (UTC)
* {{s}} Great balance between the silky water and the sharp rocks. [[User:Bo|Bo]] 10:15, 3 May 2024 (UTC)
* {{o}} The top right corner is blown out. <small>[[User:Cy|Cy]]</small>
* {{Comment}} Could be [https://example.org cropped tighter] on the left.
"""


def jpeg(colour=(120, 140, 160)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (900, 600), colour).save(buf, "JPEG")
    return buf.getvalue()


class Reply:
    def __init__(self, status=200, data=None, content=b""):
        self.status_code, self._data, self.content, self.headers = status, data, content, {}

    def json(self):
        return self._data


@pytest.fixture
def web(monkeypatch):
    """Wikimedia Commons and the rest of the web, as far as this module is concerned."""
    asked = []

    def page(i, name, licence, author="<a href='x'>Ann Lee</a>", mime="image/jpeg"):
        return {"index": i, "title": f"File:{name}.jpg", "imageinfo": [{
            "mime": mime, "thumburl": f"https://upload.example/{name}.jpg", "descriptionurl": f"https://commons.wikimedia.org/wiki/File:{name}.jpg",
            "extmetadata": {"LicenseShortName": {"value": licence}, "Artist": {"value": author}, "DateTimeOriginal": {"value": "2019-06-02 10:00"},
                            "ImageDescription": {"value": "<p>A waterfall in a forest</p>"}}}]}  # fmt: skip

    def get(url, params=None, timeout=30.0):
        asked.append((url, dict(params or {})))
        if url == masters.COMMONS and (params or {}).get("generator") == "search":
            return Reply(data={"query": {"pages": {"1": page(1, "Falls", "CC BY-SA 4.0"), "2": page(2, "Paid", "Copyrighted"),
                                                   "3": page(3, "Creek", "CC0"), "4": page(4, "Sharing", "CC BY-NC 2.0"),
                                                   "5": page(5, "Film", "CC0", mime="video/webm")}}})  # fmt: skip
        if url == masters.COMMONS:
            return Reply(data={"query": {"pages": {"9": {"title": "Commons:Featured picture candidates/File:Falls.jpg",
                                                         "revisions": [{"slots": {"main": {"*": WIKITEXT}}}]}}}})  # fmt: skip
        if url.startswith("https://upload.example/"):
            return Reply(content=jpeg())
        return Reply(status=404)

    monkeypatch.setattr(masters, "_get", get)
    monkeypatch.setattr(masters, "check_link", lambda url: {"contest.example.org": True, "gone.example.org": False}.get(url.split("/")[2]))
    monkeypatch.setattr(masters.time, "sleep", lambda s: None)
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    return asked


def test_only_free_licences_and_real_discussion():
    ok = ["CC BY-SA 4.0", "CC BY 2.0", "CC0", "Public domain", "cc by-sa 3.0 de", "PD-old"]
    no = ["CC BY-NC 2.0", "CC BY-NC-SA 4.0", "CC BY-ND 2.0", "Copyrighted", "", "All rights reserved", "Fair use"]
    assert all(masters.FREE.match(x) for x in ok) and not any(masters.FREE.match(x) for x in no)
    text = masters._discussion_text(WIKITEXT)
    assert "Support. Great balance between the silky water and the sharp rocks. Bo" in text and "Oppose. The top right corner is blown out." in text
    assert "{{" not in text and "[[" not in text and "UTC" not in text and "<small>" not in text and "cropped tighter" in text


def test_commons_is_asked_loosely_when_the_exact_words_find_little(web):
    assert masters.phrasings("Japanese traditional architecture temple") == ["Japanese traditional architecture temple", "Japanese temple", "Japanese traditional"]
    assert masters.phrasings("waterfall") == ["waterfall"] and masters.phrasings("night market") == ["night market"]
    got = masters.search_commons("waterfall long exposure forest", 3)
    assert [c["title"] for c in got] == ["Falls", "Creek"]  # free licences only, photographs only, nothing twice
    asked = [p["gsrsearch"].split('" ', 1)[1] for u, p in web if u == masters.COMMONS]
    assert asked == ["waterfall long exposure forest", "waterfall forest", "waterfall long"]  # it kept looking, since two is fewer than three


def test_a_picture_that_cannot_be_fetched_costs_nothing(analysed, fakes, web, monkeypatch):
    ctx, _ = analysed
    _, prov = fakes
    real = masters._get

    def blocked(url, params=None, timeout=30.0):
        if url.startswith("https://upload.example/"):
            raise masters.MastersError("這台電腦的網路連不到 upload.example（被代理伺服器或防火牆擋下）。")
        return real(url, params, timeout)

    monkeypatch.setattr(masters, "_get", blocked)
    res = masters.find(ctx, [{"zh": "水", "en": "water"}], web=False)
    assert res["images"] == 0 and res["missed"] == 2 and res["tokens"] == 0 and prov.calls == []  # nobody was asked to write up what is not there
    assert "連不到 upload.example" in res["notes"][0] and masters.listing(ctx)["candidates"] == []
    monkeypatch.setattr(masters, "_get", real)
    assert masters.find(ctx, [{"zh": "水", "en": "water"}], web=False)["images"] == 2  # and it is tried again next time


def test_themes_are_worked_out_on_this_machine(analysed, fakes):
    ctx, _ = analysed
    vlm, prov = fakes
    pick(ctx, 4)
    ctx.db.run("UPDATE photos SET caption='瀑布旁的小路' WHERE flag='pick'")
    t = masters.themes(ctx)
    assert t["by"] == "model" and t["photos"] == 4 and prov.calls == []  # the on-device model, nothing sent out
    assert t["themes"] == [{"zh": "長曝瀑布與溪流", "en": "waterfall long exposure forest"}, {"zh": "市場裡的人", "en": "street market portrait"}]
    plain = masters.themes(ctx, "all", use_model=False)
    assert plain["by"] == "categories" and 1 <= len(plain["themes"]) <= 4 and all(x["en"] and x["zh"] for x in plain["themes"])
    assert not any(w in x["en"].split() for x in plain["themes"] for w in ("photo", "of", "a"))
    out = masters.outgoing(ctx, [*t["themes"], {"zh": "", "en": ""}, {"zh": "自己加的", "en": ""}, "junk"])
    assert out["sends"] == ["waterfall long exposure forest", "street market portrait", "自己加的"] and out["ready"] is False and out["est_tokens"] > 0


def test_finding_keeps_what_may_be_kept_and_checks_the_rest(analysed, fakes, web):
    ctx, _ = analysed
    vlm, prov = fakes
    theme = [{"zh": "長曝瀑布與溪流", "en": "waterfall long exposure forest"}]
    res = masters.find(ctx, theme, per_theme=3)
    assert res["images"] == 2 and res["links"] == 2 and res["dropped"] == 2 and res["unverified"] == 1 and res["tokens"] > 0
    got = masters.listing(ctx)
    assert got["kept"] == [] and len(got["candidates"]) == 4  # nothing is in the collection until the user says so
    pics = [c for c in got["candidates"] if c["kind"] == "image"]
    assert [c["title"] for c in pics] == ["Creek", "Falls"] or [c["title"] for c in pics] == ["Falls", "Creek"]  # the two freely licensed ones
    falls = next(c for c in pics if c["title"] == "Falls")
    assert falls["license"] == "CC BY-SA 4.0" and falls["author"] == "Ann Lee" and "Ann Lee，CC BY-SA 4.0" in falls["attribution"] and falls["year"] == "2019"
    assert falls["has_image"] and falls["verified"] is True and "silky water" in falls["commentary"]["raw"] and falls["commentary"]["summary"]
    assert falls["lessons"][0]["when_en"] == "a long exposure photo of flowing water" and falls["theme"] == "長曝瀑布與溪流"
    with Image.open(masters.image_path(ctx, falls["id"])) as im:
        assert im.size == (900, 600)
    links = {c["url"]: c for c in got["candidates"] if c["kind"] == "link"}
    assert set(links) == {"https://contest.example.org/winners/2025/night-market", "https://talks.example.org/street-portraits"}
    assert links["https://contest.example.org/winners/2025/night-market"]["verified"] is True  # the page answered
    assert links["https://talks.example.org/street-portraits"]["verified"] is None and not any(c["has_image"] for c in links.values())
    # an address the search did not return, and a page that says it is gone, never get in

    # only the search words left the machine
    search, digest = prov.calls
    assert search["props"] == ["search"] and "waterfall long exposure forest" in search["text"] and "長曝" not in search["text"]
    assert digest["images"] == 0 and "[A1]" in digest["text"] and "[B1]" in digest["text"] and "silky water" in digest["text"]
    assert [r["purpose"] for r in ctx.db.all("SELECT purpose FROM cloud_calls ORDER BY id")] == ["masters_search", "masters_digest"]
    commons = [p for u, p in web if u == masters.COMMONS]
    assert 'incategory:"Featured pictures on Wikimedia Commons" waterfall long exposure forest' == commons[0]["gsrsearch"]

    again = masters.find(ctx, theme, per_theme=3)
    assert again["found"] == 0 and len(masters.listing(ctx)["candidates"]) == 4  # the same things are not offered twice
    only = masters.find(ctx, [{"zh": "別的", "en": "something else"}], commons=True, web=False)
    assert only["links"] == 0 and len(prov.calls) == 4  # no web search was made

    with pytest.raises(ValueError):
        masters.find(ctx, [])


def test_web_search_needs_a_key_and_commons_does_not(analysed, fakes, web, monkeypatch):
    ctx, _ = analysed
    _, prov = fakes
    monkeypatch.delenv("GEMINI_API_KEY")
    assert masters.searcher(ctx) is None and masters.outgoing(ctx, [{"zh": "水", "en": "water"}])["via"] is None
    with pytest.raises(CloudError, match="API key，或安裝 Gemini CLI"):
        masters.find(ctx, [{"zh": "水", "en": "water"}])
    res = masters.find(ctx, [{"zh": "水", "en": "water"}], web=False)
    assert res["images"] == 2 and res["tokens"] == 0 and prov.calls == []  # free, and nothing went to any model
    falls = next(c for c in masters.listing(ctx)["candidates"] if c["title"] == "Falls")
    assert falls["commentary"]["summary"] == "" and "silky water" in falls["commentary"]["raw"] and falls["lessons"] == []

    # with no outside model at all, the on-device model works out what to learn from the reviewers' discussion itself
    masters.decide(ctx, falls["id"], "kept")
    done = masters.study(ctx)
    assert done["works"] == 1 and done["viewed"] == 1 and done["added"] == 2 and prov.calls == []
    assert len(masters.listing(ctx)["kept"][0]["lessons"]) == 2 and len(seminar.knowledge(ctx)["rules"]) == 2


def test_the_search_goes_through_whichever_gemini_is_set_up(analysed, fakes, web, monkeypatch):
    ctx, _ = analysed
    _, prov = fakes
    from photosift.cloud import cli as cli_mod

    theme = [{"zh": "水", "en": "water"}]
    api = masters.outgoing(ctx, theme)
    assert masters.searcher(ctx)["access"] == "api" and api["via"] == "api" and api["ready"]  # a key is stored
    monkeypatch.setattr(cli_mod, "find_cli", lambda tool, override="": "/opt/homebrew/bin/gemini" if tool == "gemini" else None)
    ctx.settings.cloud.access["gemini"] = "cli"
    assert masters.searcher(ctx)["access"] == "cli"  # Settings says the command-line tool, so that is what searches
    monkeypatch.delenv("GEMINI_API_KEY")
    ctx.settings.cloud.access["gemini"] = "api"
    out = masters.outgoing(ctx, theme)
    assert out["via"] == "cli" and out["ready"] and out["est_tokens"] > api["est_tokens"]  # no key, but the tool is there; and it costs more
    res = masters.find(ctx, theme, commons=False)
    assert res["links"] == 2 and [c["props"] for c in prov.calls] == [["search"], ["items"]]
    ctx.settings.cloud.access["gemini"] = "agy"  # the subscription tool is not used for searching
    assert masters.searcher(ctx)["access"] == "cli"
    monkeypatch.setattr(cli_mod, "find_cli", lambda tool, override="": "/opt/homebrew/bin/agy" if tool == "agy" else None)
    assert masters.searcher(ctx) is None and not masters.outgoing(ctx, theme)["ready"]


def test_forwarding_links_are_followed_or_left_out(analysed, fakes, web, monkeypatch):
    ctx, _ = analysed
    _, prov = fakes
    fwd = "https://vertexaisearch.cloud.google.com/grounding-api-redirect/"
    leads = {fwd + "AAA_1-x==": "https://contest.example.org/winners/falls", fwd + "BBB2": None}
    monkeypatch.setattr(masters, "where_it_leads", lambda link: leads[link])
    text, lost = masters.settle(f"1. Falls {fwd}AAA_1-x== good.\n2. Mist: {fwd}BBB2\n3. again {fwd}AAA_1-x==")
    assert lost == 1 and text.count("https://contest.example.org/winners/falls") == 2 and "vertexaisearch" not in text and masters.NO_ADDRESS in text

    # the command-line tool's search hands back forwarding links: what is kept is the page itself, never the link
    prov.search = lambda prompt, max_tokens=6000: (
        f"1. Night Market - {fwd}AAA_1-x== judges praised the light.\n2. A talk: {fwd}BBB2", type("R", (), {"input_tokens": 9, "output_tokens": 1, "model": "m", "seconds": 0.1, "images": 0, "data": {}})())
    seen = {}
    real = prov.generate

    def digest(**k):
        seen["text"] = k["parts"][0]
        return type("R", (), {"input_tokens": 5, "output_tokens": 5, "model": "m", "seconds": 0.1, "images": 0, "data": {"items": [
            {"ref": "B1", "url": "https://contest.example.org/winners/falls", "title": "Night Market", "lessons": []},
            {"ref": "B1", "url": fwd + "BBB2", "title": "A talk", "lessons": []}]}})()

    prov.generate = digest
    res = masters.find(ctx, [{"zh": "水", "en": "water"}], commons=False)
    prov.generate = real
    assert res["links"] == 1 and res["unfollowed"] == 1 and "暫時轉址" in " ".join(res["notes"]) and "vertexaisearch" not in seen["text"]
    assert [c["url"] for c in masters.listing(ctx)["candidates"]] == ["https://contest.example.org/winners/falls"]


def test_any_teacher_can_write_up_what_was_found(analysed, fakes, web, monkeypatch):
    ctx, _ = analysed
    _, prov = fakes
    monkeypatch.delenv("GEMINI_API_KEY")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    ctx.settings.cloud.panel = [{"provider": "claude", "access": "api"}]
    res = masters.find(ctx, [{"zh": "水", "en": "water"}], web=False)  # the shared pictures need no search engine, only someone to read the discussion
    assert res["images"] == 2 and res["tokens"] > 0 and [c["props"] for c in prov.calls] == [["items"]]
    falls = next(c for c in masters.listing(ctx)["candidates"] if c["title"] == "Falls")
    assert falls["commentary"]["summary"] and falls["lessons"]


def test_the_user_decides_and_the_model_studies_for_free(analysed, fakes, web):
    ctx, _ = analysed
    vlm, prov = fakes
    masters.find(ctx, [{"zh": "長曝瀑布與溪流", "en": "waterfall long exposure forest"}])
    cands = masters.listing(ctx)["candidates"]
    with pytest.raises(ValueError, match="還沒有可以研習的作品"):
        masters.study(ctx)
    falls, creek = (next(c for c in cands if c["title"] == t) for t in ("Falls", "Creek"))
    link = next(c for c in cands if c["kind"] == "link")
    file = masters.image_path(ctx, creek["id"])
    masters.decide(ctx, falls["id"], "kept")
    masters.decide(ctx, link["id"], "kept")
    masters.decide(ctx, creek["id"], "rejected")
    assert not file.exists()  # a picture that was turned down is not kept on disk
    with pytest.raises(KeyError):
        masters.image_path(ctx, creek["id"])
    now = masters.listing(ctx)
    assert {c["id"] for c in now["kept"]} == {falls["id"], link["id"]} and len(now["candidates"]) == 1
    assert masters.find(ctx, [{"zh": "長曝瀑布與溪流", "en": "waterfall long exposure forest"}])["images"] == 0  # nor offered again

    calls = len(prov.calls)
    seminar.save_knowledge(ctx, ["原本的原則"], "", "user")
    res = masters.study(ctx)
    assert res["works"] == 2 and res["viewed"] == 1 and res["added"] == 2 and res["tokens"] == 0 and len(prov.calls) == calls  # no tokens
    assert res["verdict"] is None and res["adopted"]  # no seminar yet to check the notebook against
    rules = seminar.knowledge(ctx)["rules"]
    assert rules[0]["text"] == "原本的原則" and len(rules) == 3 and rules[1]["when"] == "長時間曝光的水景" and seminar.knowledge(ctx)["source"] == "masters"
    asked = [s for s in vlm.systems if "進修" in s]
    assert len(asked) == 1
    st = masters.listing(ctx)["studies"][0]
    assert st["titles"] == [falls["title"], link["title"]] and str(falls["id"]) in st["own"] and st["reflection"].startswith("測試文字")
    assert [c["studied"] for c in masters.listing(ctx)["kept"]] == [1, 1]

    # once there is a seminar, a change made from studying is checked against it and held back if it made things worse
    pick(ctx, 4)
    seminar.run(ctx)
    base = seminar.knowledge(ctx)
    real = vlm.chat_json

    def harsh(system, user, images=None, schema=None, **k):
        d = real(system, user, images, schema, **k)
        return {**d, **{dim: 1 for dim, _ in seminar.DIMS}} if system.count("我的話") >= 3 and "overall" in d else d

    vlm.chat_json = harsh
    again = masters.study(ctx, ids=[falls["id"]])
    assert again["verdict"] == "worse" and again["adopted"] is False and seminar.knowledge(ctx)["id"] == base["id"]
    assert masters.listing(ctx)["studies"][0]["check"]["photos"] == 4

    # stopping in the middle of the check leaves the notebook as it was
    vlm.chat_json = real
    seen = []
    stopped = masters.study(ctx, ids=[falls["id"]], progress=lambda done, total, msg: seen.append(msg), cancelled=lambda: any("複習" in m for m in seen))
    assert stopped == {"cancelled": True} and seminar.knowledge(ctx)["id"] == base["id"] and len(masters.listing(ctx)["studies"]) == 2


@pytest.fixture
def client(ctx, library, fakes):
    app = create_app(ctx)
    with TestClient(app) as c:
        c.app_ctx, c.library = ctx, library
        yield c


def test_masters_over_http(client, web):
    analyse(client)
    ctx = client.app_ctx
    assert client.get("/api/masters").json()["candidates"] == []
    pick(ctx, 3)
    ctx.db.run("UPDATE photos SET caption='瀑布' WHERE flag='pick'")
    t = client.post("/api/masters/themes", json={"source": "picks"}).json()
    assert t["by"] == "model" and len(t["themes"]) == 2
    out = client.post("/api/masters/outgoing", json={"themes": t["themes"]}).json()
    assert out["sends"] == [x["en"] for x in t["themes"]] and out["ready"]
    assert client.post("/api/masters/find", json={"themes": t["themes"], "commons": False, "web": False}).status_code == 400
    client.post("/api/masters/find", json={"themes": t["themes"][:1], "per_theme": 2})
    j = wait(client)
    assert j["status"] == "done" and j["result"]["images"] == 2 and j["result"]["links"] == 2
    cands = client.get("/api/masters").json()["candidates"]
    pic = next(c for c in cands if c["has_image"])
    img = client.get(f"/api/masters/{pic['id']}/image")
    assert img.status_code == 200 and img.headers["content-type"] == "image/jpeg"
    link = next(c for c in cands if not c["has_image"])
    assert client.get(f"/api/masters/{link['id']}/image").status_code == 404
    kept = client.patch(f"/api/masters/{pic['id']}", json={"status": "kept"}).json()
    assert [c["id"] for c in kept["kept"]] == [pic["id"]]
    assert client.patch(f"/api/masters/{pic['id']}", json={"status": "nope"}).status_code == 400 and client.patch("/api/masters/999", json={"status": "kept"}).status_code == 404
    client.post("/api/masters/study", json={})
    j = wait(client)
    assert j["status"] == "done" and j["result"]["works"] == 1 and j["result"]["added"] == 1
    assert len(notebook.current(ctx, "judge")["rules"]) == 1 and client.get("/api/masters").json()["studies"][0]["added"]
