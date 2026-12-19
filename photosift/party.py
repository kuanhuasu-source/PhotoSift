"""A gathering, shared with the friends who were there.

The question is not whether a photo is good, it is whether the people in it would want it:
eyes open, a natural face, nobody cut in half or caught mid-bite. And the set should cover
the whole evening and everyone who came. So the work is:

    photos      the best frame of each burst from the chosen events, minus the blurred and the badly exposed
    people      faces found and grouped on the device; the user names them (see faces.py)
    look        the on-device model reads each photo as one to share: who is in it, eyes, expression,
                the moment, what is wrong with it. One photo at a time, nothing leaves the computer
    parts       the evening cut where the camera went quiet, each part named from what was in it
    choose      a share for every part, a group photo where there is one, near-repeats left out, and then
                everyone who came given at least two good photos of themselves
    retouch     gentle edits proposed by the on-device model, applied only when the user takes them
    words       a message for the group chat and a line for each part, from text alone
    share       photos sized to pass around (2048 px), sRGB, no location, a cover collage, the words
"""

from __future__ import annotations

import io
import json
import math
import time
import zipfile
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

from . import contest, editing, faces, imaging, local_vlm, retouch, sport, submission
from .cloud import CloudError, get_provider
from .context import Ctx

DEFAULT_SPEC = {
    "count": 40,          # photos to share
    "px": 2048,           # long side: sharp on a phone or a laptop, a few hundred KB to a MB each
    "quality": 85,
    "cap_mb": 0,          # a ceiling for the whole folder, 0 for none; the program sizes the photos to fit
    "exif": "time",       # time: only when it was taken | none. Location is never kept
    "tone": "輕鬆",
    "names": False,       # whether the words may mention people by the names given to faces
    "notes": "",          # what the user wants the words to carry: who to thank, what happened
    "per_person": 2,      # good photos of each person who came, when there are that many
    "kind": "party",      # party | sport: a race day, sorted by bursts and by the one the photos are for (sport.py)
    "others": 3,          # sport: the best bursts kept from each race besides the subject's
    "subject": None,      # sport: the person the photos are for
    "refs": [],           # sport: points the user clicked on the subject, {photo_id, x, y} in 0-1
    "who": "",            # sport: what to call the subject (弟弟); empty: 主角
    "nots": [],           # sport: faces the user said are not the subject
}
SPORT_DEFAULTS = {"kind": "sport", "px": 0, "quality": 95, "exif": "camera"}  # kept or shown as work: full size, the camera's record
TONES = {"輕鬆": "輕鬆、口語，像在群組裡跟朋友聊天", "溫馨": "溫暖、真誠，帶一點感謝", "正式": "得體、簡潔，適合社團或公司活動"}
EXIF_POLICIES = ("time", "none", "camera")  # camera: everything the camera wrote except the location
SIZES = (1600, 2048, 2560, 3072)  # and 0: the original size
FLAWS = ["閉眼", "表情尷尬", "正在吃東西", "背對鏡頭", "人被切到", "模糊", "太暗", "被東西擋住"]
KINDS = {"group": "合照", "people": "人物", "candid": "抓拍", "food": "食物", "venue": "場地", "detail": "細節", "other": "其他"}
GAP_MIN = 15 * 60     # a quiet spell this long may end a part of the evening
MAX_PARTS = 8
SAME = 0.93           # two photos this alike and taken within SAME_S of each other: only the better one is shared
SAME_S = 120
IDENTICAL = 0.975     # this alike at any time: the same picture
GENTLE = ("這是要分享給朋友的聚會照片，不是作品：修得自然、溫和。膚色要自然，暗的室內可以提亮，但不要改變現場的氣氛，"
          "不要做風格化的調色，不要裁掉任何人，水平歪了可以轉正。")  # fmt: skip


# ----------------------------------------------------------------------- setup


def clean_spec(s: dict) -> dict:
    def num(key, lo, hi, cast=int):
        try:
            return cast(min(max(float(s.get(key)), lo), hi))
        except (TypeError, ValueError):
            return DEFAULT_SPEC[key]

    px = num("px", 0, 6000)
    refs = []
    for r in s.get("refs") or []:
        try:
            refs.append({"photo_id": int(r["photo_id"]), "x": round(min(max(float(r["x"]), 0.0), 1.0), 4), "y": round(min(max(float(r["y"]), 0.0), 1.0), 4)})
        except (TypeError, ValueError, KeyError):
            continue
    try:
        subject = int(s["subject"]) if s.get("subject") else None
    except (TypeError, ValueError):
        subject = None
    return {
        "count": num("count", 1, 500),
        "px": 0 if px < 400 else min(SIZES, key=lambda v: abs(v - px)),
        "quality": num("quality", 60, 95),
        "cap_mb": num("cap_mb", 0, 4000, float),
        "exif": s.get("exif") if s.get("exif") in EXIF_POLICIES else "time",
        "tone": s.get("tone") if s.get("tone") in TONES else DEFAULT_SPEC["tone"],
        "names": bool(s.get("names")),
        "notes": " ".join(str(s.get("notes") or "").split())[:600],
        "per_person": num("per_person", 0, 10),
        "kind": "sport" if s.get("kind") == "sport" else "party",
        "others": num("others", 0, 20),
        "subject": subject,
        "refs": refs[-12:],
        "who": " ".join(str(s.get("who") or "").split())[:12],
        "nots": [int(v) for v in (s.get("nots") or []) if str(v).isdigit()][-300:],
    }


def is_sport(p: dict) -> bool:
    return p["spec"]["kind"] == "sport"


def create(ctx: Ctx, name: str, event_ids: list[int], spec: dict | None = None) -> int:
    events = [int(e) for e in event_ids if ctx.db.one("SELECT 1 FROM events WHERE id=?", (int(e),))]
    if not events:
        raise ValueError("請選一個活動（相片庫依時間和地點自動切出的事件）。")
    if not name.strip():
        name = ctx.db.val("SELECT title FROM events WHERE id=?", (events[0],)) or "聚會"
    cur = ctx.db.run("INSERT INTO parties(name, created_at, event_ids, spec) VALUES (?,?,?,?)",
                     (name.strip()[:80], time.time(), json.dumps(events), json.dumps(clean_spec({**_defaults(spec), **(spec or {})}))))  # fmt: skip
    pid = cur.lastrowid
    refresh(ctx, pid)
    return pid


def _defaults(spec: dict | None) -> dict:
    return {**DEFAULT_SPEC, **(SPORT_DEFAULTS if (spec or {}).get("kind") == "sport" else {})}


def get(ctx: Ctx, pid: int) -> dict:
    r = ctx.db.one("SELECT * FROM parties WHERE id=?", (pid,))
    if r is None:
        raise KeyError(pid)
    d = dict(r)
    for k in ("event_ids", "spec", "segments", "words", "packages"):
        d[k] = json.loads(d[k]) if d[k] else None
    d["spec"] = clean_spec({**_defaults(d["spec"]), **d["spec"]})
    return d


def _put(ctx: Ctx, pid: int, **cols) -> None:
    sets = ", ".join(f"{k}=?" for k in cols)
    ctx.db.run(f"UPDATE parties SET {sets} WHERE id=?",
               (*(json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v for v in cols.values()), pid))  # fmt: skip


def update(ctx: Ctx, pid: int, name: str | None = None, spec: dict | None = None) -> None:
    p = get(ctx, pid)
    if name is not None and name.strip():
        _put(ctx, pid, name=name.strip()[:80])
    if spec is not None:
        _put(ctx, pid, spec=clean_spec({**p["spec"], **spec, "kind": p["spec"]["kind"]}))  # a party does not turn into a race day


def delete(ctx: Ctx, pid: int) -> None:
    ctx.db.run("DELETE FROM parties WHERE id=?", (pid,))


def listing(ctx: Ctx) -> list[dict]:
    out = []
    for r in ctx.db.all("SELECT id FROM parties ORDER BY created_at DESC"):
        p = get(ctx, r["id"])
        n = ctx.db.val("SELECT COUNT(*) FROM party_photos WHERE party_id=?", (p["id"],))
        chosen = chosen_ids(ctx, p["id"])
        out.append({"id": p["id"], "name": p["name"], "photos": n, "chosen": len(chosen), "count": p["spec"]["count"], "kind": p["spec"]["kind"],
                    "cover_id": chosen[0] if chosen else None})  # fmt: skip
    return out


# ---------------------------------------------------------------------- photos


def _candidates(ctx: Ctx, events: list[int]) -> tuple[list[int], dict]:
    """Every photo of the gathering, except the ones the user rejected, documents and files that cannot be read.

    The library's own grouping is not used here: it joins photos that look alike within minutes, and at a party
    the same table and the same people make almost every photo look like the one before, so an evening collapses
    into a handful of groups. Burst frames stay, because one of them may be the frame where everyone's eyes are
    open; near-identical ones are left out only when choosing. Blur and exposure are judged, not assumed.
    """
    ids = ",".join(str(int(e)) for e in events) or "NULL"
    rows = ctx.db.all(f"SELECT id, error, flag, category FROM photos WHERE event_id IN ({ids}) ORDER BY taken_ts, id")
    out, why = [], {"total": len(rows), "rejected": 0, "documents": 0, "unreadable": 0}
    for r in rows:
        if r["error"] is not None:
            why["unreadable"] += 1
        elif r["flag"] == "reject":
            why["rejected"] += 1
        elif (r["category"] or "") == "document" and r["flag"] != "pick":
            why["documents"] += 1
        else:
            out.append(r["id"])
    return out, why


def refresh(ctx: Ctx, pid: int) -> dict:
    """Brings the photo list up to date with the library. What the model and the user said about a photo is kept."""
    p = get(ctx, pid)
    want, why = _candidates(ctx, p["event_ids"])
    have = {r["photo_id"] for r in ctx.db.all("SELECT photo_id FROM party_photos WHERE party_id=?", (pid,))}
    with ctx.db.tx() as c:
        for ph in want:
            if ph not in have:
                c.execute("INSERT INTO party_photos(party_id, photo_id) VALUES (?,?)", (pid, ph))
        gone = have - set(want)
        for ph in gone:  # gone from the events or rejected since, unless the user said to keep it here
            c.execute("DELETE FROM party_photos WHERE party_id=? AND photo_id=? AND COALESCE(mine,'')<>'keep'", (pid, ph))
    if is_sport(p):
        sport.read_times(ctx, pid)
    _put(ctx, pid, segments=_parts(ctx, pid, p.get("segments")))
    return {"photos": len(want), "added": len(set(want) - have), "left_out": why}


def _rows(ctx: Ctx, pid: int) -> list[dict]:
    rows = ctx.db.all(
        "SELECT pp.*, p.taken_ts, p.taken_at, p.caption, p.vlm, p.vlm_score, p.aesthetic, p.sharp, p.group_id, p.width, p.height, p.path, p.filename "
        "FROM party_photos pp JOIN photos p ON p.id=pp.photo_id WHERE pp.party_id=? AND p.error IS NULL ORDER BY COALESCE(pp.ts, p.taken_ts), p.filename, p.id",
        (pid,),
    )
    out = []
    for r in rows:
        d = dict(r)
        d["look"] = json.loads(d["look"]) if d["look"] else None
        d["vlm"] = json.loads(d["vlm"]) if d["vlm"] else {}
        out.append(d)
    return out


# ----------------------------------------------------------------------- parts


def split(times: list[float | None], gap_min: float = GAP_MIN, max_parts: int = MAX_PARTS, min_size: int = 4) -> list[int]:
    """Where the evening breaks: the indices that start a new part. Long quiet spells first, small parts folded in."""
    known = [(i, t) for i, t in enumerate(times) if t is not None]
    if len(known) < 2 * min_size:
        return [0]
    gaps = sorted(((known[k + 1][1] - known[k][1], known[k + 1][0]) for k in range(len(known) - 1)), reverse=True)
    med = float(np.median([g for g, _ in gaps])) if gaps else 0
    starts = sorted(i for g, i in gaps[: max_parts - 1] if g >= max(gap_min, 4 * med))
    bounds = [0] + starts
    changed = True
    while changed and len(bounds) > 1:  # a part with too few photos joins the neighbour it is closest to in time
        changed = False
        ends = bounds[1:] + [len(times)]
        for k, (a, b) in enumerate(zip(bounds, ends)):
            if b - a < min_size:
                bounds.pop(k if k > 0 else 1)
                changed = True
                break
    return bounds


def _clock(ts: float | None) -> str:
    return time.strftime("%H:%M", time.localtime(ts)) if ts else ""


def _parts(ctx: Ctx, pid: int, old: list[dict] | None) -> list[dict]:
    rows = _rows(ctx, pid)
    if not rows:
        return []
    race = is_sport(get(ctx, pid))
    bounds = sport.race_bounds(rows) if race else split([r["taken_ts"] for r in rows])
    word = "場" if race else "段"
    ends = bounds[1:] + [len(rows)]
    out = []
    for k, (a, b) in enumerate(zip(bounds, ends)):
        seg = {"start": rows[a]["taken_ts"], "end": rows[b - 1]["taken_ts"], "first": rows[a]["photo_id"], "n": b - a, "title": "", "by": ""}
        for o in old or []:  # a name the user or the model gave survives as long as the part starts at the same photo
            if o.get("first") == seg["first"] and o.get("by") and o.get("title"):
                seg["title"], seg["by"] = o["title"], o.get("by", "")
        out.append(seg)
    days = {time.strftime("%Y%m%d", time.localtime(s["start"])) for s in out if s["start"]}
    for k, s in enumerate(out):
        if not s["title"]:
            t = time.localtime(s["start"]) if s["start"] else None
            date = f"{t.tm_mon}/{t.tm_mday} " if t and len(days) > 1 else ""
            s["title"] = f"第 {k + 1} {word}　{date}{_clock(s['start'])}–{_clock(s['end'])}" if s["start"] else f"第 {k + 1} {word}"
    return out


def _part_of(rows: list[dict], segments: list[dict]) -> dict[int, int]:
    firsts = [s["first"] for s in segments]
    out, k = {}, -1
    for r in rows:
        if r["photo_id"] in firsts:
            k = firsts.index(r["photo_id"])
        out[r["photo_id"]] = max(k, 0)
    return out


PART_SCHEMA = {"type": "object", "properties": {"titles": {"type": "array", "items": {"type": "string"}}}, "required": ["titles"]}


def name_parts(ctx: Ctx, pid: int) -> dict:
    """The on-device model names each part of the evening from what the photos show. Text only."""
    p = get(ctx, pid)
    rows = _rows(ctx, pid)
    segs = p["segments"] or []
    if not segs:
        return {"named": 0}
    part = _part_of(rows, segs)
    lines = []
    for k, s in enumerate(segs):
        caps = [(r["look"] or {}).get("caption") or r["caption"] or "" for r in rows if part[r["photo_id"]] == k]
        caps = [c for c in caps if c][:12]
        lines.append(f"第 {k + 1} 段（{_clock(s['start'])}–{_clock(s['end'])}，{s['n']} 張）：" + ("；".join(caps) or "沒有描述"))
    vlm = local_vlm.LocalVLM(ctx.settings.local, role="judge")
    data = vlm.chat_json("你在幫忙整理一場聚會的照片。只輸出 JSON。",
                         f"這場聚會的照片依時間分成 {len(segs)} 段，下面是每一段照片的描述。請替每一段取一個 2 到 6 個字的標題，"
                         "說的是那時候大家在做什麼（例如「到場」「開動」「切蛋糕」「合照」「續攤」），不要猜人名。"
                         f"titles 剛好 {len(segs)} 個，順序和下面一樣。\n\n" + "\n".join(lines),
                         None, PART_SCHEMA, max_tokens=400)  # fmt: skip
    titles = [str(t).strip()[:12] for t in data.get("titles") or []]
    named = 0
    for s, t in zip(segs, titles):
        if t and s.get("by") != "user":
            s["title"], s["by"] = t, "model"
            named += 1
    _put(ctx, pid, segments=segs)
    return {"named": named}


def rename_part(ctx: Ctx, pid: int, k: int, title: str) -> None:
    segs = get(ctx, pid)["segments"] or []
    if not 0 <= k < len(segs):
        raise KeyError(k)
    segs[k]["title"], segs[k]["by"] = " ".join(str(title).split())[:20] or segs[k]["title"], "user"
    _put(ctx, pid, segments=segs)


# ------------------------------------------------------------------------ look


LOOK_SYSTEM = (
    "你在幫忙整理一場聚會的照片，要挑出值得分享給與會朋友的。判斷的標準不是攝影比賽，而是：照片裡的人會不會想收到這張。\n"
    "- 有人閉眼、表情尷尬、正在嚼東西、被切掉半張臉，就不適合分享，即使構圖很好。\n"
    "- 自然的笑容、大家看起來開心、有那一刻的氣氛，比技術完美重要。\n"
    "- 沒有人的照片（食物、場地、細節）可以分享，但通常一個時段幾張就夠。\n"
    "- caption 只描述畫面裡看得到的事，不要猜人名、關係或身分。\n"
    "只輸出 JSON，用繁體中文。"
)
LOOK_V = 2  # the reading changed (a close-up and a focus verdict): earlier readings are done again
FOCUS = ("sharp", "soft", "blurry")
LOOK_SCHEMA = {
    "type": "object",
    "properties": {
        "people": {"type": "integer"},
        "focus": {"type": "string", "enum": list(FOCUS)},
        "kind": {"type": "string", "enum": list(KINDS)},
        "eyes_closed": {"type": "boolean"},
        "faces": {"type": "integer"},
        "moment": {"type": "integer"},
        "share": {"type": "integer"},
        "flaws": {"type": "array", "items": {"type": "string", "enum": FLAWS}},
        "caption": {"type": "string"},
    },
    "required": ["people", "focus", "kind", "eyes_closed", "faces", "moment", "share", "flaws", "caption"],
}
LOOK_ASK = ("第一張是整張聚會照片，第二張是從原圖放大的局部（最大的那張臉，沒有臉就是畫面中央），用來看清不清楚、眼睛有沒有張開。請回答：\n"
            "- people：畫面裡大約有幾個人（看得到臉或身體的）\n"
            "- focus：看第二張，主體清不清楚。sharp 清楚；soft 略軟，但在手機上看不太出來；blurry 糊掉（手震、對焦失敗、人在動），"
            "在手機上就看得出來。對焦在背景、人是糊的也算 blurry\n- kind：合照 group、人物 people、抓拍 candid、食物 food、場地 venue、"
            "細節 detail、其他 other\n- eyes_closed：有沒有人明顯閉著眼睛（沒有人就是 false）\n- faces：人的表情自然好看的程度，1 到 5（沒有人就給 3）\n"
            "- moment：有沒有拍到氣氛或有趣的瞬間，1 到 5\n- share：照片裡的人會不會想收到這張，1 到 5\n- flaws：有的問題，沒有就給空陣列\n"
            "- caption：一句話描述畫面，30 個字以內")  # fmt: skip


def _clean_look(d: dict) -> dict:
    def n(v, lo=1, hi=5, default=3):
        try:
            return int(min(max(int(v), lo), hi))
        except (TypeError, ValueError):
            return default

    flaws = [f for f in (d.get("flaws") or []) if f in FLAWS][:4]
    focus = d.get("focus") if d.get("focus") in FOCUS else "soft"  # not said: not counted as sharp
    if "模糊" in flaws:
        focus = "blurry"
    return {"v": LOOK_V, "focus": focus, "people": n(d.get("people"), 0, 200, 0), "kind": d.get("kind") if d.get("kind") in KINDS else "other",
            "eyes_closed": bool(d.get("eyes_closed")), "faces": n(d.get("faces")), "moment": n(d.get("moment")), "share": n(d.get("share")),
            "flaws": flaws, "caption": str(d.get("caption") or "").strip()[:60]}  # fmt: skip


def current(lk: dict | None) -> bool:
    """Read the way photos are read now. An older reading is used until it is done again, but never chooses alone."""
    return bool(lk) and lk.get("v", 1) >= LOOK_V


CLOSE = 2400  # the close-up is cut from a picture this large


def close_up(ctx: Ctx, ph: int, box: tuple | None) -> bytes:
    """The largest face, or the middle of the frame, at close to full detail: enough to see focus and eyes."""
    im, _ = imaging.load_image(Path(ctx.db.val("SELECT path FROM photos WHERE id=?", (ph,))), CLOSE)  # read from the original: no cache to fill
    W, H = im.size
    if box:
        x, y, w, h = box
        side = max(w * W, h * H) * 2.4
        cx, cy = (x + w / 2) * W, (y + h / 2) * H
    else:
        side = 0.42 * min(W, H)
        cx, cy = W / 2, H / 2
    side = min(max(side, 256), W, H)
    left, top = min(max(cx - side / 2, 0), W - side), min(max(cy - side / 2, 0), H - side)
    crop = im.crop((round(left), round(top), round(left + side), round(top + side)))
    return imaging.jpeg_bytes(imaging.resized(crop.convert("RGB"), 768), 90)


def look(ctx: Ctx, pid: int, progress=lambda done, total, msg: None, cancelled=lambda: False, redo: bool = False) -> dict:
    """The on-device model reads every photo not read the current way. Photos go to the local model only."""
    todo = [r for r in _rows(ctx, pid) if redo or not current(r["look"])]
    who = faces.in_photos(ctx, [r["photo_id"] for r in todo])
    vlm = local_vlm.LocalVLM(ctx.settings.local, role="judge")
    px = ctx.settings.local.image_px
    n = failed = 0
    t0 = time.time()
    progress(0, len(todo), f"地端模型看照片（{vlm.model}）")
    for r in todo:
        if cancelled():
            break
        try:
            big = max(who.get(r["photo_id"], []), key=lambda f: f["px"], default=None)
            shots = [ctx.look_bytes(r["photo_id"], px), close_up(ctx, r["photo_id"], (big["x"], big["y"], big["w"], big["h"]) if big else None)]
            d = _clean_look(vlm.chat_json(LOOK_SYSTEM, LOOK_ASK, shots, LOOK_SCHEMA, max_tokens=500))
        except local_vlm.LocalModelError:
            failed += 1
            if failed >= 5 and n == 0:
                raise
            continue
        except OSError:
            failed += 1
            continue
        ctx.db.run("UPDATE party_photos SET look=?, look_model=? WHERE party_id=? AND photo_id=?",
                   (json.dumps(d, ensure_ascii=False), vlm.model, pid, r["photo_id"]))  # fmt: skip
        n += 1
        progress(n + failed, len(todo), f"地端模型看照片（{vlm.model}，每張約 {(time.time() - t0) / n:.0f} 秒）")
    return {"looked": n, "failed": failed, "left": len(todo) - n - failed, "seconds": round(time.time() - t0)}


# ---------------------------------------------------------------------- choose


SOFT_FACE = 0.35   # a face this much less detailed than the evening's typical face is taken as blurred
SOFT_PHOTO = 0.35  # the same for the whole frame, when no face is large enough to measure


def measure(ctx: Ctx, rows: list[dict], who: dict[int, list[dict]] | None = None) -> None:
    """Adds to each row what decides it: `blur` (sharp, soft, blurry), `ok` (may be chosen by the program) and `s`.

    Two witnesses for blur: the model's verdict on the close-up, and a measurement against this evening's own
    photos (dim rooms make every photo softer, so a fixed line would not do). The model has the last word on a
    photo it calls sharp; a measured soft face it did not call sharp counts as blurred.
    """
    who = who if who is not None else faces.in_photos(ctx, [r["photo_id"] for r in rows])
    face = {}
    for r in rows:
        big = [f["sharp"] for f in who.get(r["photo_id"], []) if f["px"] >= 60 and f["sharp"] is not None]
        if big:
            face[r["photo_id"]] = max(big)
    fmed = float(np.median(list(face.values()))) if len(face) >= 5 else None
    pmed = float(np.median([r["sharp"] for r in rows if r["sharp"]])) if sum(1 for r in rows if r["sharp"]) >= 5 else None
    for r in rows:
        ph, lk = r["photo_id"], r.get("look") or {}
        if ph in face:
            soft = fmed is not None and face[ph] < SOFT_FACE * fmed
        else:
            soft = pmed is not None and (r["sharp"] or 0) < SOFT_PHOTO * pmed
        focus = lk.get("focus")
        if focus == "blurry" or (soft and focus != "sharp"):
            r["blur"] = "blurry"
        elif focus == "soft" or soft:
            r["blur"] = "soft"
        else:
            r["blur"] = "sharp"
        r["measured_soft"] = soft
        r["s"] = score(r)
        r["ok"] = r["blur"] != "blurry" and not lk.get("eyes_closed")


def score(r: dict) -> float:
    """0-100: would the people in it want it. Without the model's reading, the photo's own quality stands in."""
    q = min(max((r["vlm_score"] if r.get("vlm_score") is not None else (r["aesthetic"] or 50)) / 100, 0.0), 1.0)  # both out of 100
    lk = r.get("look")
    if lk and lk.get("sport"):  # a burst frame on a race day
        return sport.score(r)
    blur = {"soft": 12, "blurry": 40}.get(r.get("blur"), 0)
    if not lk:
        return round(max(100 * (0.25 + 0.5 * q) - blur, 0.0), 1)
    s = 100 * (0.45 * (lk["share"] - 1) / 4 + 0.2 * ((lk["faces"] - 1) / 4 if lk["people"] else 0.6) + 0.2 * (lk["moment"] - 1) / 4 + 0.15 * q)
    if lk["eyes_closed"]:
        s -= 25
    s -= blur + 8 * len([f for f in lk["flaws"] if f not in ("閉眼", "模糊")][:2])
    return round(max(s, 0.0), 1)


def _measure(ctx: Ctx, p: dict, rows: list[dict], who: dict) -> list | None:
    """Blur, scores and what may be chosen; a race day is judged burst by burst."""
    if is_sport(p):
        return sport.measure(ctx, p, rows, who)
    measure(ctx, rows, who)
    return None


def _good_of(f: dict, r: dict) -> bool:
    """A photo that shows this face well enough to count as a good photo of them."""
    return f["known"] and f["px"] >= faces.MIN_ID_PX and r.get("ok", True) and r.get("blur") != "soft" and (r["s"] if "s" in r else score(r)) >= 35


def choose(ctx: Ctx, pid: int) -> dict:
    """The program's selection. The user's keep and drop always win; everything else is chosen again."""
    p = get(ctx, pid)
    if is_sport(p):
        return sport.choose(ctx, pid)
    spec, segs = p["spec"], p["segments"] or []
    before = set(chosen_ids(ctx, pid))
    rows = [r for r in _rows(ctx, pid) if r["mine"] != "drop"]
    if not rows:
        return {"chosen": 0, "added": 0, "removed": len(before), "unread": 0, "held_back": 0, "short": 0}
    who = faces.in_photos(ctx, [r["photo_id"] for r in rows])
    measure(ctx, rows, who)
    read = any(current(r["look"]) for r in rows)
    # what the program may pick: read the way photos are read now (unless nothing is, without the model), not blurred, eyes open
    pool = [r for r in rows if r["ok"] and (current(r["look"]) or not read)]
    unread = sum(1 for r in rows if read and not current(r["look"]) and r["mine"] != "keep")
    held_back = sum(1 for r in rows if not r["ok"] and r["mine"] != "keep")
    part = _part_of(rows, segs) if segs else {r["photo_id"]: 0 for r in rows}
    nparts = max(part.values()) + 1
    _, vid, mat = ctx.vectors()
    vrow = {int(v): i for i, v in enumerate(vid)}

    when = {r["photo_id"]: r["taken_ts"] for r in rows}

    def alike(a: int, b: int) -> bool:
        if a not in vrow or b not in vrow:
            return False
        sim = float(mat[vrow[a]] @ mat[vrow[b]])
        close = when.get(a) is not None and when.get(b) is not None and abs(when[a] - when[b]) <= SAME_S
        return sim >= IDENTICAL or (close and sim >= SAME)

    chosen: dict[int, str] = {r["photo_id"]: "你留下的" for r in rows if r["mine"] == "keep"}
    target = max(spec["count"], len(chosen))
    left = target - len(chosen)
    by_part = [sorted([r for r in pool if part[r["photo_id"]] == k], key=lambda r: -r["s"]) for k in range(nparts)]
    weights = [math.sqrt(len(b)) for b in by_part]
    quota = [max(1, round(left * w / (sum(weights) or 1))) if b else 0 for w, b in zip(weights, by_part)]

    def take(r: dict, why: str) -> bool:
        if r["photo_id"] in chosen or any(alike(r["photo_id"], c) for c in chosen if part.get(c) == part[r["photo_id"]]):
            return False
        chosen[r["photo_id"]] = why
        return True

    for k, b in enumerate(by_part):  # the best group photo of each part
        group = [r for r in b if (r["look"] or {}).get("kind") == "group" or (r["look"] or {}).get("people", 0) >= 5]
        if group and group[0]["s"] >= 40 and take(group[0], "這一段的合照"):
            quota[k] -= 1
    for k, b in enumerate(by_part):
        for r in b:
            if quota[k] <= 0:
                break
            if take(r, f"「{segs[k]['title'] if k < len(segs) else '這一段'}」裡最好的幾張之一"):
                quota[k] -= 1
    # everyone who came gets good photos of themselves
    by_id = {r["photo_id"]: r for r in rows}
    in_pool = {r["photo_id"] for r in pool}
    folks = [pe for pe in faces.people(ctx, [r["photo_id"] for r in rows]) if not pe["hidden"] and len(pe["photos"]) >= 2]
    added = []
    for pe in sorted(folks, key=lambda pe: len(pe["photos"])):
        good = [ph for ph in pe["photos"] if ph in in_pool and any(f["person_id"] == pe["id"] and _good_of(f, by_id[ph]) for f in who.get(ph, []))]
        need = min(spec["per_person"], len(good)) - sum(ph in chosen for ph in good)
        for ph in sorted((g for g in good if g not in chosen), key=lambda g: -by_id[g]["s"]):
            if need <= 0:
                break
            label = pe["name"] or f"人物 {pe['id']}"
            if take(by_id[ph], f"補上 {label} 的照片"):
                added.append(ph)
                need -= 1
    for r in sorted(pool, key=lambda r: -r["s"]):  # short of the count, when parts were small: the best of the rest
        if len(chosen) >= target:
            break
        take(r, "整場裡分數高的")
    # back to the count: the weakest of the program's own choices go, never the user's, a group photo or someone's only good one
    while len(chosen) > target:
        cover = {}
        for pe in folks:
            mine = [ph for ph in chosen if any(f["person_id"] == pe["id"] and _good_of(f, by_id[ph]) for f in who.get(ph, []))]
            if len(mine) <= spec["per_person"]:
                for ph in mine:
                    cover[ph] = True
        spare = [ph for ph, why in chosen.items() if why != "你留下的" and why != "這一段的合照" and ph not in cover]
        if not spare:
            break
        del chosen[min(spare, key=lambda ph: by_id[ph]["s"])]
    with ctx.db.tx() as c:
        c.execute("UPDATE party_photos SET auto=0, why=NULL WHERE party_id=?", (pid,))
        for ph, why in chosen.items():
            c.execute("UPDATE party_photos SET auto=1, why=? WHERE party_id=? AND photo_id=?", (why, pid, ph))
    after = set(chosen_ids(ctx, pid))
    return {"chosen": len(after), "for_people": len([a for a in added if a in chosen]), "added": len(after - before), "removed": len(before - after),
            "unread": unread, "held_back": held_back, "short": max(target - len(after), 0)}  # fmt: skip


def decide(ctx: Ctx, pid: int, photo_id: int, mine: str | None) -> None:
    if mine not in ("keep", "drop", None):
        raise ValueError(mine)
    ctx.db.run("UPDATE party_photos SET mine=? WHERE party_id=? AND photo_id=?", (mine, pid, photo_id))


def chosen_ids(ctx: Ctx, pid: int) -> list[int]:
    """What will be shared, in the order it happened: the user's keeps and the program's choices the user did not drop."""
    return [r["photo_id"] for r in ctx.db.all(
        "SELECT pp.photo_id FROM party_photos pp JOIN photos p ON p.id=pp.photo_id WHERE pp.party_id=? "
        "AND (pp.mine='keep' OR (pp.auto=1 AND COALESCE(pp.mine,'')<>'drop')) ORDER BY COALESCE(pp.ts, p.taken_ts), p.filename, p.id", (pid,))]  # fmt: skip


def coverage(ctx: Ctx, pid: int) -> list[dict]:
    """Each person: how many photos they are in, and how many good ones of them will be shared."""
    rows = {r["photo_id"]: r for r in _rows(ctx, pid)}
    ids = list(rows)
    shared = set(chosen_ids(ctx, pid))
    who = faces.in_photos(ctx, ids)
    _measure(ctx, get(ctx, pid), list(rows.values()), who)
    out = []
    for pe in faces.people(ctx, ids):
        good = {ph for ph in pe["photos"] if any(f["person_id"] == pe["id"] and _good_of(f, rows[ph]) for f in who.get(ph, []))}
        out.append({**{k: pe[k] for k in ("id", "name", "hidden", "cover_face")}, "face_ids": pe["face_ids"][:12], "photos": len(pe["photos"]), "good": len(good),
                    "shared": len(shared & set(pe["photos"])), "shared_good": len(shared & good)})  # fmt: skip
    return out


# --------------------------------------------------------------------- retouch


def retouch_state(ctx: Ctx, ids: list[int]) -> dict:
    from . import retouch_batch

    kept = retouch_batch._stored(ctx)
    out = {"edited": 0, "pending": [], "none": 0}
    for ph in ids:
        have = kept.get(ph) or {}
        prop = have.get("proposal") or {}
        if have.get("recipe"):
            out["edited"] += 1
        elif prop.get("state") == "pending":
            out["pending"].append(ph)
        else:
            out["none"] += 1
    return out


# ----------------------------------------------------------------------- words


WORDS_SCHEMA = {
    "type": "object",
    "properties": {"message": {"type": "string"},
                   "parts": {"type": "array", "items": {"type": "object", "properties": {"title": {"type": "string"}, "line": {"type": "string"}},
                                                        "required": ["title", "line"], "additionalProperties": False}},
                   "thanks": {"type": "string"}},
    "required": ["message", "parts", "thanks"],
    "additionalProperties": False,
}  # fmt: skip
WORDS_SYSTEM = ("你在幫一位拍照的朋友，替一場聚會的照片寫要貼到群組的文字。只能用提供的資料：不要編造沒有提到的人名、事件、地點或感受，"
                "不要加主題標籤。語氣自然，像朋友寫的，不像廣告。全部用繁體中文。")  # fmt: skip


def _event_facts(ctx: Ctx, p: dict) -> list[str]:
    out = []
    ids = ",".join(str(int(e)) for e in p["event_ids"]) or "NULL"
    for r in ctx.db.all(f"SELECT title, start_ts, end_ts, place FROM events WHERE id IN ({ids}) ORDER BY start_ts"):
        if r:
            day = time.strftime("%Y/%m/%d", time.localtime(r["start_ts"])) if r["start_ts"] else ""
            out.append("　".join(v for v in (day, r["place"] or "") if v))
    return out


def words_text(ctx: Ctx, pid: int) -> str:
    """Everything the writer is given, as text. Shown to the user before anything is sent."""
    p = get(ctx, pid)
    spec, segs = p["spec"], p["segments"] or []
    rows = {r["photo_id"]: r for r in _rows(ctx, pid)}
    ids = chosen_ids(ctx, pid)
    part = _part_of(list(rows.values()), segs) if segs else {}
    lines = [f"聚會名稱：{p['name']}"] + [f"日期與地點：{f}" for f in _event_facts(ctx, p) if f]
    lines.append(f"要分享的照片：{len(ids)} 張")
    for k, s in enumerate(segs):
        caps = [(rows[ph]["look"] or {}).get("caption") or rows[ph]["caption"] or "" for ph in ids if part.get(ph) == k]
        caps = [c.strip().rstrip("。.") for c in caps if c][:10]
        named = f"「{s['title']}」" if s.get("by") else ""  # a default title only repeats the time
        lines.append(f"時段 {k + 1}{named}（{_clock(s['start'])}–{_clock(s['end'])}）：" + ("；".join(caps) or "（沒有描述）"))
    if spec["names"]:
        named = [c["name"] for c in coverage(ctx, pid) if c["name"] and not c["hidden"] and c["shared"]]
        if named:
            lines.append("照片裡有：" + "、".join(named))
    if spec["notes"]:
        lines.append(f"拍照的人想說的：{spec['notes']}")
    lines.append(
        f"\n請寫：\n- message：貼到群組的開場訊息，60 到 160 個字，語氣{TONES[spec['tone']]}。說照片整理好了、大概有什麼，可以有一兩個表情符號\n"
        f"- parts：每個時段一句話（20 個字以內），剛好 {len(segs)} 個，依時段順序；title 照抄時段標題，沒有標題就用 2 到 6 個字概括那一段\n"
        "- thanks：一句結尾，例如謝謝大家或下次再聚；拍照的人有提到要謝誰才寫名字"
        + ("" if spec["names"] else "\n- 不要寫任何人名")
    )
    return "\n".join(lines)


def write_words(ctx: Ctx, pid: int, use_cloud: bool = True) -> dict:
    p = get(ctx, pid)
    if not chosen_ids(ctx, pid):
        raise ValueError("還沒有選好要分享的照片。")
    user = words_text(ctx, pid)
    tokens = 0
    if use_cloud:
        prov = get_provider(ctx.settings)
        res = prov.generate(system=WORDS_SYSTEM, parts=[user], schema=WORDS_SCHEMA, max_tokens=2000)
        contest.log_call(ctx, res, prov.name, "party_words", None)
        data, tokens, model = res.data, res.input_tokens + res.output_tokens, res.model
    else:
        vlm = local_vlm.LocalVLM(ctx.settings.local, role="judge")
        data, model = vlm.chat_json(WORDS_SYSTEM + "\n只輸出 JSON。", user, None, WORDS_SCHEMA, max_tokens=900), vlm.model
    message = str(data.get("message") or "").strip()[:600]
    if not message:
        raise CloudError("模型沒有寫出文字，請再試一次。")
    segs = p["segments"] or []
    got = [d for d in data.get("parts") or [] if isinstance(d, dict)]
    parts = [{"title": s["title"], "line": str(got[k].get("line") if k < len(got) else "").strip()[:80]} for k, s in enumerate(segs)]
    words = {"message": message, "parts": parts, "thanks": str(data.get("thanks") or "").strip()[:200], "model": model, "tokens": tokens,
             "at": time.time(), "cloud": use_cloud}  # fmt: skip
    _put(ctx, pid, words=words)
    return words


def set_words(ctx: Ctx, pid: int, patch: dict) -> None:
    w = get(ctx, pid)["words"] or {"message": "", "parts": [], "thanks": ""}
    for k in ("message", "thanks"):
        if k in patch:
            w[k] = str(patch[k] or "")[:1000]
    if isinstance(patch.get("parts"), list):
        w["parts"] = [{"title": str(d.get("title", ""))[:20], "line": str(d.get("line", ""))[:200]} for d in patch["parts"] if isinstance(d, dict)]
    _put(ctx, pid, words=w)


def words_plain(p: dict) -> str:
    w = p["words"] or {}
    out = [w.get("message", "")]
    parts = [d for d in w.get("parts") or [] if d.get("line")]
    if parts:
        out += [""] + [f"【{d['title']}】{d['line']}" for d in parts]
    if w.get("thanks"):
        out += ["", w["thanks"]]
    return "\n".join(out).strip()


# ----------------------------------------------------------------------- share


def _taken_exif(path: Path) -> bytes | None:
    """Only when it was taken, for sorting in a phone's album. No camera, no location."""
    try:
        with Image.open(path) as src:
            ex = src.getexif()
            when = ex.get_ifd(0x8769).get(0x9003) or ex.get(0x0132)
    except Exception:
        return None
    if not when:
        return None
    out = Image.Exif()
    out[0x0132] = when
    out[0x0112] = 1
    out.get_ifd(0x8769)[0x9003] = when
    return out.tobytes()


def _camera_exif(path: Path) -> bytes | None:
    """Everything the camera wrote (time, camera, lens, exposure) except where it was: the GPS block is dropped."""
    try:
        with Image.open(path) as src:
            ex = src.getexif()
            if not len(ex):
                return None
            ex.get_ifd(0x8769)  # load the exposure block so it is written back
            if 0x8825 in ex:
                del ex[0x8825]
            ex[0x0112] = 1  # the pixels are upright now
            return ex.tobytes()
    except Exception:
        return None


def shareable(ctx: Ctx, ph: int, px: int) -> Image.Image:
    """The photo as it looks now, at full quality, in sRGB, no larger than px (0: as large as it is)."""
    r = ctx.db.one("SELECT path FROM photos WHERE id=?", (ph,))
    im, _ = imaging.load_image(Path(r["path"]))
    recipe = retouch.load(ctx, ph)["recipe"]
    if recipe and not editing.is_identity(recipe):
        im = editing.render(im, recipe)
    im = submission.to_srgb(im).convert("RGB")
    if px and max(im.size) > px:  # 0: the original size
        im = imaging.resized(im, px)
    return im


def collage(images: list[Image.Image], title: str, sub: str, side: int = 2048) -> Image.Image:
    """A square cover for the album or the chat: the highlights in rows that fill the width, the name on top."""
    from . import poster

    canvas = Image.new("RGB", (side, side), (250, 249, 246))
    draw = ImageDraw.Draw(canvas)
    m, gap = round(side * 0.045), round(side * 0.012)
    regular, heavy = poster.find_fonts()
    y = m
    if regular and title:
        size = side * 0.06
        f = poster._font(heavy, size)
        while draw.textlength(title, font=f) > side - 2 * m and size > side * 0.03:
            size *= 0.92
            f = poster._font(heavy, size)
        draw.text((m, y), title, font=f, fill=(28, 28, 28))
        y += round(size * 1.35)
        if sub:
            f = poster._font(regular, side * 0.026)
            draw.text((m, y), sub, font=f, fill=(110, 110, 110))
            y += round(side * 0.026 * 1.9)
    rows = poster.layout([im.width / im.height for im in images], side - 2 * m, side - m - y, gap)
    for row in rows:
        for i, x, ry, w, h in row:
            tile = images[i].resize((max(round(w), 1), max(round(h), 1)), Image.Resampling.LANCZOS)
            canvas.paste(tile, (round(m + x), round(y + ry)))
    return canvas


def highlights(rows: list[dict], ids: list[int], part: dict, n: int = 9) -> list[int]:
    """The cover's photos: the best of each part first, a group photo among them, then the next best."""
    by = {r["photo_id"]: r for r in rows}
    ranked = sorted(ids, key=lambda ph: -score(by[ph]))
    out: list[int] = []
    group = [ph for ph in ranked if (by[ph]["look"] or {}).get("kind") == "group"]
    if group:
        out.append(group[0])
    for k in sorted({part.get(ph, 0) for ph in ids}):
        best = next((ph for ph in ranked if part.get(ph, 0) == k and ph not in out), None)
        if best is not None and len(out) < n:
            out.append(best)
    out += [ph for ph in ranked if ph not in out][: n - len(out)]
    return sorted(out, key=lambda ph: (by[ph]["taken_ts"] or 0, ph))


def build(ctx: Ctx, pid: int, dest: str, make_zip: bool = False, progress=lambda done, total, msg: None) -> dict:
    """Photos sized for a chat app, a cover collage and the words, in one folder."""
    p = get(ctx, pid)
    spec, segs = p["spec"], p["segments"] or []
    ids = chosen_ids(ctx, pid)
    if not ids:
        raise ValueError("還沒有選好要分享的照片。")
    rows = _rows(ctx, pid)
    by = {r["photo_id"]: r for r in rows}
    missing = [ph for ph in ids if not Path(by[ph]["path"]).exists()]
    if missing:
        raise ValueError(f"有 {len(missing)} 張的原始檔已經不在原本的位置，例如 {by[missing[0]]['filename']}。")
    part = _part_of(rows, segs) if segs else {}
    star: set[int] = set()
    if is_sport(p):  # the subject's frames carry their name in the file name
        bs = sport.measure(ctx, p, rows, faces.in_photos(ctx, [r["photo_id"] for r in rows]))
        star = {r["photo_id"] for i in sport.subject_bursts(p, bs) for r in bs[i]}
        tag = submission._safe(sport.subject_name(ctx, spec))
    folder = submission._free(Path(dest).expanduser(), f"{submission._safe(p['name'])}_{'精選' if is_sport(p) else '分享照片'}")
    (folder / "照片").mkdir(parents=True)
    each = spec["cap_mb"] * 1e6 * 0.97 / (len(ids) + 2) if spec["cap_mb"] else None  # the cover counts as two photos
    total, smallest, longest = 0, None, 0
    for i, ph in enumerate(ids, 1):
        progress(i - 1, len(ids) + 2, f"輸出第 {i} 張")
        im = shareable(ctx, ph, spec["px"])
        longest = max(longest, max(im.size))
        extra = {"icc_profile": submission._SRGB}
        ex = {"time": _taken_exif, "camera": _camera_exif}.get(spec["exif"], lambda _: None)(Path(by[ph]["path"]))
        if ex:
            extra["exif"] = ex
        k = part.get(ph, 0)
        seg = (segs[k]["title"] if segs[k].get("by") else f"第{k + 1}{'場' if is_sport(p) else '段'}") if segs else ""  # a default title is only the time
        if ph in star:
            seg = f"{seg}_{tag}" if seg else tag
        target = submission._free(folder / "照片", f"{i:03d}{'_' + submission._safe(seg) if seg else ''}.jpg")
        if each:
            data, _, size = submission._fit_jpeg(im, int(each), extra)
            target.write_bytes(data)
            smallest = min(smallest or size[0], max(size))
        else:
            im.save(target, "JPEG", quality=spec["quality"], optimize=True, progressive=True, **extra)
        total += target.stat().st_size
    progress(len(ids), len(ids) + 2, "製作封面拼圖")
    picks = highlights(rows, ids, part)
    tiles = []
    for ph in picks:
        im, _ = imaging.load_image(ctx.look(ph, 1024))
        tiles.append(im.convert("RGB"))
    day = next((f for f in _event_facts(ctx, p) if f), "")
    cover = collage(tiles, p["name"], f"{day}　{len(ids)} 張".strip())
    if each:
        data = submission._fit_jpeg(cover, int(2 * each), {"icc_profile": submission._SRGB})[0]
    else:
        buf = io.BytesIO()
        cover.save(buf, "JPEG", quality=88, optimize=True, icc_profile=submission._SRGB)
        data = buf.getvalue()
    (folder / "封面拼圖.jpg").write_bytes(data)
    total += len(data)
    text = words_plain(p)
    if text:
        (folder / "分享文案.txt").write_text(text + "\n", "utf-8")
    out = {"folder": str(folder), "zip": None, "count": len(ids), "bytes": total, "px": smallest or longest, "at": time.time()}
    if make_zip:
        progress(len(ids) + 1, len(ids) + 2, "壓縮中")
        archive = str(folder) + ".zip"
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_STORED, allowZip64=True) as z:  # JPEGs do not compress further
            for f in sorted(folder.rglob("*")):
                if f.is_file():
                    z.write(f, f"{folder.name}/{f.relative_to(folder)}")
        out["zip"] = archive
    _put(ctx, pid, packages=(p["packages"] or [])[-9:] + [out])
    progress(len(ids) + 2, len(ids) + 2, "完成")
    return out


def package_folder(ctx: Ctx, pid: int, at: float) -> Path | None:
    for pk in get(ctx, pid)["packages"] or []:
        if abs(pk["at"] - at) < 0.01 and Path(pk["folder"]).is_dir():
            return Path(pk["folder"])
    return None


def estimate(ctx: Ctx, pid: int) -> dict:
    """Roughly how big the folder will be, from a few photos encoded at the size they will be shared at."""
    p = get(ctx, pid)
    px, q = p["spec"]["px"], p["spec"]["quality"]
    ids = chosen_ids(ctx, pid)
    if not ids:
        return {"bytes": 0, "each": 0}
    sample = ids[:: max(len(ids) // 4, 1)][:4]
    sizes = []
    for ph in sample:
        r = ctx.db.one("SELECT width, height FROM photos WHERE id=?", (ph,))
        side = max(r["width"] or 0, r["height"] or 0) or px or 4000
        target = min(px, side) if px else side
        try:
            im, _ = imaging.load_image(ctx.look(ph, min(target, 2400)))
        except OSError:
            continue
        im = imaging.resized(im.convert("RGB"), target)
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=q, optimize=True, progressive=True)
        sizes.append(len(buf.getvalue()) * (target / max(im.size)) ** 2)  # a preview smaller than the share grows by area
    each = float(np.mean(sizes)) if sizes else 0.0
    if p["spec"]["cap_mb"]:
        each = min(each, p["spec"]["cap_mb"] * 1e6 / (len(ids) + 2))
    return {"bytes": round(each * len(ids)), "each": round(each)}


# ----------------------------------------------------------------------- state


def state(ctx: Ctx, pid: int) -> dict:
    p = get(ctx, pid)
    rows = _rows(ctx, pid)
    segs = p["segments"] or []
    part = _part_of(rows, segs) if segs else {r["photo_id"]: 0 for r in rows}
    ids = [r["photo_id"] for r in rows]
    shared = set(chosen_ids(ctx, pid))
    who = faces.in_photos(ctx, ids)
    race = is_sport(p)
    bs = _measure(ctx, p, rows, who)
    photos = []
    for r in rows:
        ph = r["photo_id"]
        photos.append({"photo_id": ph, "part": part.get(ph, 0), "score": r["s"], "look": r["look"], "auto": bool(r["auto"]), "why": r["why"],
                       "blur": r["blur"], "measured_soft": r["measured_soft"], "read": r["cand"] if race else current(r["look"]),
                       "burst": r.get("burst"), "file": r["filename"],
                       "mine": r["mine"], "shared": ph in shared, "time": _clock(r["taken_ts"]),
                       "people": [{"id": f["person_id"], "name": f["name"] or ""} for f in who.get(ph, []) if f["person_id"] and not f["hidden"]],
                       "faces": len(who.get(ph, []))})  # fmt: skip
    scanned = len(ids) - len(faces.unscanned(ctx, ids))
    looked = sum(1 for r in rows if (sport.current(r["look"]) if race else current(r["look"])))
    _, left_out = _candidates(ctx, p["event_ids"])
    events = [dict(r) for r in ctx.db.all(f"SELECT id, title, start_ts, end_ts, count FROM events WHERE id IN ({','.join(str(e) for e in p['event_ids'])})")]
    return {
        "id": p["id"], "name": p["name"], "spec": p["spec"], "tones": list(TONES), "sizes": ([0] if race else []) + list(SIZES), "events": events,
        "kind": p["spec"]["kind"], "sport": sport.burst_state(ctx, p, rows, bs, shared) if race else None,
        "segments": segs, "photos": photos, "shared": len(shared), "left_out": left_out,
        "faces": {"scanned": scanned, "total": len(ids), "ready": faces.models_ready(ctx), **faces.unknown_faces(ctx, ids)},
        "people": coverage(ctx, pid),
        "looked": looked,
        "retouch": retouch_state(ctx, [ph for ph in ids if ph in shared]),
        "words": p["words"], "words_plain": words_plain(p),
        "packages": [{**pk, "exists": Path(pk["folder"]).is_dir()} for pk in (p["packages"] or [])],
    }  # fmt: skip


# ------------------------------------------------------------------- prepare


def prepare(ctx: Ctx, pid: int, job, do_faces: bool = True, do_look: bool = True, redo: bool = False) -> dict:
    """Everything before the user looks: faces found and grouped, each photo read, the parts named, a selection made.

    Each step does only what is not done yet. Without the on-device model the selection still comes, from the
    photos' own quality, and the user is told.
    """
    out: dict = {"refresh": refresh(ctx, pid)}
    ids = [r["photo_id"] for r in _rows(ctx, pid)]
    if do_faces and not job.cancelled():
        job.stage = "找出照片裡的人"
        faces.ensure_models(ctx, job.progress)
        out["faces"] = faces.scan(ctx, ids, job.progress, job.cancelled)
        out["people"] = faces.cluster(ctx, ids)
    if do_look and not job.cancelled() and is_sport(get(ctx, pid)):
        job.stage = "地端模型看連拍"
        try:
            out["judge"] = sport.judge(ctx, pid, job.progress, job.cancelled, redo)
        except local_vlm.LocalModelError as e:
            out["look_error"] = str(e)
    elif do_look and not job.cancelled():
        job.stage = "地端模型看照片"
        try:
            out["look"] = look(ctx, pid, job.progress, job.cancelled, redo)
            if not job.cancelled():
                out["parts"] = name_parts(ctx, pid)
        except local_vlm.LocalModelError as e:
            out["look_error"] = str(e)
    job.stage = "選照片"
    out["choose"] = choose(ctx, pid)
    return out
