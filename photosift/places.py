"""A place for every photo, in words: worked out on this machine from the position and the picture, asked when unsure.

The position the camera recorded says which town; it cannot say which temple, street or viewpoint. The
picture sometimes can. So the on-device model is shown both, for a group of photos taken together, and
writes a short description. What it reads from the position is fact; what it reads from the picture is
a guess, and it is asked to say how sure it is. When it is not sure, or there is no position at all, it
writes a question for the photographer, with a few likely answers, and its guess stands until answered.

Photos are handled in groups (the same outing, within a few hundred metres) so that two thousand photos
make a few hundred questions at most, not two thousand. Nothing leaves the machine.

What the photographer writes is never overwritten by the model.
"""

from __future__ import annotations

import json
import time

from PIL import Image

from . import editing, geocode, imaging, local_vlm
from .context import Ctx
from .jobs import Job

NEAR_KM = 1.0         # photos of one outing within this distance of one another are taken to be at one place
SHOWN = 3             # photos of a group the model looks at
MAX_PLACE = 40
SURE = ("high", "medium", "low")

SCHEMA = {
    "type": "object",
    "properties": {
        "place": {"type": "string"},
        "sure": {"type": "string", "enum": list(SURE)},
        "question": {"type": "string"},
        "options": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["place", "sure", "question", "options"],
    "additionalProperties": False,
}

SYSTEM = (
    "你是協助攝影師整理照片的編輯，要替一組在同一個地方拍的照片寫一句地點描述。只輸出 JSON，用繁體中文。\n"
    "- 程式從 GPS 查到的城市和國家是事實，可以直接用。\n"
    "- 具體的景點、建築、街道名稱只能在畫面裡看得出來時才寫（看得到招牌、或是非常有辨識度的地標）。沒有把握就寫到你確定的程度為止，"
    "例如「京都市區的寺院庭園」，不要猜一個名字。\n"
    "- 不知道的事不要編造。"
)


def _spots(rows: list) -> dict[int, tuple]:
    """Each photo's spot: (outing, n). Photos of one outing join a spot when they are within NEAR_KM of any photo in it,
    so a walk along a street stays one spot while two sights across town stay two. No position: one spot per outing."""
    out: dict[int, tuple] = {}
    by_event: dict = {}
    for r in rows:
        by_event.setdefault(r["event_id"], []).append(r)
    for ev, rs in by_event.items():
        placed = [r for r in rs if r["lat"] is not None and r["lon"] is not None]
        for r in rs:
            if r not in placed:
                out[r["id"]] = (ev, None)
        parent = {r["id"]: r["id"] for r in placed}

        def root(i):
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i

        for a_i, a in enumerate(placed):
            for b in placed[a_i + 1:]:
                if geocode.haversine_km(a["lat"], a["lon"], b["lat"], b["lon"]) <= NEAR_KM:
                    parent[root(a["id"])] = root(b["id"])
        for r in placed:
            out[r["id"]] = (ev, root(r["id"]))
    return out


def groups(ctx: Ctx, scope: str = "picks") -> list[dict]:
    """Photos taken together at one place, best candidates first. A burst counts once but is described as a whole."""
    where = "p.error IS NULL AND p.is_best=1 AND COALESCE(p.flag,'') != 'reject'" + (" AND p.flag='pick'" if scope == "picks" else "")
    rows = ctx.db.all(f"SELECT p.id, p.group_id, p.event_id, p.lat, p.lon, p.caption, p.place_desc, p.place_by, p.flag, "
                      f"COALESCE(p.vlm_score, p.prefilter, 0) q FROM photos p WHERE {where} ORDER BY (p.flag='pick') DESC, q DESC, p.id")  # fmt: skip
    spot = _spots(rows)
    members: dict = {}
    for r in ctx.db.all("SELECT id, group_id FROM photos WHERE error IS NULL"):
        members.setdefault(r["group_id"], []).append(r["id"])
    out: dict[tuple, dict] = {}
    for r in rows:
        g = out.setdefault(spot[r["id"]], {"key": list(spot[r["id"]]), "event_id": r["event_id"], "lat": r["lat"], "lon": r["lon"], "best": [], "ids": [],
                                     "captions": [], "described": 0, "by_user": 0})  # fmt: skip
        g["best"].append(r["id"])
        g["ids"] += members.get(r["group_id"], [r["id"]])
        if r["caption"] and len(g["captions"]) < 6:
            g["captions"].append(r["caption"])
        g["described"] += bool(r["place_desc"])
        g["by_user"] += r["place_by"] == "user"
    return list(out.values())


def plan(ctx: Ctx, scope: str = "picks") -> dict:
    gs = groups(ctx, scope)
    return {"groups": len(gs), "todo": sum(1 for g in gs if g["described"] < len(g["best"])), "photos": sum(len(g["best"]) for g in gs),
            "described": sum(g["described"] for g in gs), "no_gps": sum(len(g["best"]) for g in gs if g["lat"] is None),
            "questions": ctx.db.val("SELECT COUNT(*) FROM place_questions WHERE status='open'") or 0}  # fmt: skip


def _near(g: dict) -> dict | None:
    return geocode.nearest(g["lat"], g["lon"], 150.0) if g["lat"] is not None else None


def _ask(ctx: Ctx, vlm, g: dict) -> dict:
    near = _near(g)
    title = ctx.db.val("SELECT title FROM events WHERE id=?", (g["event_id"],)) if g["event_id"] else None
    shown = g["best"][:SHOWN]
    tiles = []
    for pid in shown:
        with Image.open(ctx.look_thumb(pid)) as im:
            tiles.append(im.convert("RGB"))
    sheet = imaging.jpeg_bytes(editing.contact_sheet(tiles, list(range(1, len(tiles) + 1)), cols=len(tiles)), 85)
    if near:
        where = f"GPS：最近的城市是 {near['label']}，距離約 {near['km']:.0f} 公里（座標 {g['lat']:.4f}, {g['lon']:.4f}）。"
    elif g["lat"] is not None:
        where = f"GPS 座標 {g['lat']:.4f}, {g['lon']:.4f}，附近 150 公里內查不到城市（可能在山區、海上或郊外）。"
    else:
        where = "這組照片沒有 GPS，只能從畫面判斷。"
    user = (
        f"這是同一個地方拍的 {len(g['best'])} 張照片，總表裡是其中 {len(tiles)} 張。\n{where}\n"
        + (f"這次外出的名稱：{title}\n" if title else "")
        + ("地端模型對這幾張照片的描述：\n" + "\n".join(f"- {c[:80]}" for c in g["captions"]) + "\n" if g["captions"] else "")
        + "\n請寫：\n"
        f"- place：地點描述，{MAX_PLACE // 2} 字以內，從大到小，例如「日本京都 東山的石板坡道」「冰島南岸的黑沙灘」\n"
        "- sure：你對具體位置的把握。只知道城市、不知道具體在哪裡是 low；看得出是哪一類地方但叫不出名字是 medium；"
        "畫面裡有清楚的招牌或地標是 high\n"
        "- question：sure 不是 high 時，寫一個問題請攝影師補充（例如「這是京都的哪一間寺院？」）；是 high 就留空字串\n"
        "- options：問題的 3 個可能答案，每個 15 字以內，要是從畫面和 GPS 看來合理的不同答案；沒有問題就給空陣列"
    )
    d = vlm.chat_json(SYSTEM, user, [sheet], SCHEMA, max_tokens=500)
    place = " ".join(str(d.get("place") or "").split())[:MAX_PLACE]
    sure = d.get("sure") if d.get("sure") in SURE else "low"
    if g["lat"] is None and sure == "high":
        sure = "medium"  # with no position the picture alone is never taken as certain
    question = " ".join(str(d.get("question") or "").split())[:120]
    options = list(dict.fromkeys(" ".join(str(o).split())[:30] for o in (d.get("options") or []) if str(o).strip()))[:4]
    if sure != "high" and not question:
        question = "這組照片是在哪裡拍的？" if not near else f"這組照片在{near['label']}的哪裡？"
    return {"place": place or (near["label"] if near else ""), "sure": sure, "question": question if sure != "high" else "", "options": options,
            "shown": shown, "near": near["label"] if near else None}  # fmt: skip


def describe(ctx: Ctx, job: Job, scope: str = "picks", limit: int = 0, redo: bool = False) -> dict:
    """Writes a place for each group still without one. Free: everything runs on this machine."""
    vlm = local_vlm.LocalVLM(ctx.settings.local, role="annotator")
    todo = [g for g in groups(ctx, scope) if redo or g["described"] < len(g["best"])]
    todo = [g for g in todo if g["by_user"] < len(g["best"])]  # the photographer has said where all of these are
    if limit:
        todo = todo[:limit]
    done = asked = failed = 0
    t0 = time.time()
    job.progress(0, len(todo), f"地端模型判斷地點（{vlm.model}）")
    for g in todo:
        if job.cancelled():
            break
        try:
            a = _ask(ctx, vlm, g)
        except (local_vlm.LocalModelError, OSError):
            failed += 1
            if failed >= 5 and done == 0:
                raise
            continue
        ids = list(dict.fromkeys(g["ids"]))
        marks = ",".join("?" * len(ids))
        if a["place"]:
            ctx.db.run(f"UPDATE photos SET place_desc=?, place_by='model', place_sure=? WHERE id IN ({marks}) AND COALESCE(place_by,'') != 'user'",
                       (a["place"], a["sure"], *ids))  # fmt: skip
        key = json.dumps(g["key"])
        mine = set(ids)  # an open question about any of these photos is replaced, even if the spots were drawn differently then
        stale = [q["id"] for q in ctx.db.all("SELECT id, photo_ids FROM place_questions WHERE status='open'") if mine & set(json.loads(q["photo_ids"]))]
        if stale:
            ctx.db.run(f"DELETE FROM place_questions WHERE id IN ({','.join('?' * len(stale))})", tuple(stale))
        if a["question"]:
            ctx.db.run("INSERT INTO place_questions(gkey, photo_ids, shown, guess, near, question, options, status, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                       (key, json.dumps(ids), json.dumps(a["shown"]), a["place"], a["near"], a["question"], json.dumps(a["options"], ensure_ascii=False),
                        "open", time.time()))  # fmt: skip
            asked += 1
        done += 1
        job.progress(done + failed, len(todo), f"地端模型判斷地點（每組約 {(time.time() - t0) / done:.0f} 秒）")
    left = sum(1 for g in groups(ctx, scope) if g["described"] < len(g["best"]))
    return {"groups": done, "asked": asked, "failed": failed, "left": left, "seconds": round(time.time() - t0, 1)}


def questions(ctx: Ctx) -> list[dict]:
    out = []
    for r in ctx.db.all("SELECT * FROM place_questions WHERE status='open' ORDER BY id"):
        out.append({"id": r["id"], "photo_ids": json.loads(r["photo_ids"]), "shown": json.loads(r["shown"]), "guess": r["guess"], "near": r["near"],
                    "question": r["question"], "options": json.loads(r["options"] or "[]")})  # fmt: skip
    return out


def answer(ctx: Ctx, qid: int, text: str | None) -> dict:
    """The photographer's answer: it becomes the place of every photo in the group. None keeps the model's guess."""
    r = ctx.db.one("SELECT * FROM place_questions WHERE id=?", (qid,))
    if r is None:
        raise KeyError(qid)
    text = " ".join(str(text or "").split())[:MAX_PLACE * 2]
    ids = json.loads(r["photo_ids"])
    if text:
        ctx.db.run(f"UPDATE photos SET place_desc=?, place_by='user', place_sure='high' WHERE id IN ({','.join('?' * len(ids))})", (text, *ids))
    ctx.db.run("UPDATE place_questions SET status=?, answer=? WHERE id=?", ("answered" if text else "skipped", text, qid))
    return {"photos": len(ids), "place": text or r["guess"]}


def set_place(ctx: Ctx, pid: int, text: str) -> dict:
    """One photo's place, as the photographer writes it. Empty clears it."""
    text = " ".join(str(text or "").split())[:MAX_PLACE * 2]
    ctx.db.run("UPDATE photos SET place_desc=?, place_by=?, place_sure=? WHERE id=?", (text or None, "user" if text else None, "high" if text else None, pid))
    return {"id": pid, "place_desc": text or None}


def recent(ctx: Ctx, n: int = 24) -> list[dict]:
    """Places written so far, one row per place, with how many photos carry it."""
    rows = ctx.db.all("SELECT place_desc, place_by, COUNT(*) n, MIN(id) cover FROM photos "
                      "WHERE place_desc IS NOT NULL AND is_best=1 GROUP BY place_desc, place_by ORDER BY n DESC LIMIT ?", (n,))  # fmt: skip
    return [dict(r) for r in rows]
