"""A race day: a thousand burst frames shot while panning, down to the frames worth keeping.

A sports gathering (party.py with kind "sport") is sorted differently from an evening with friends:

    times       sub-second capture times, so the frames of a burst fall in the order they were shot
    bursts      frames shot less than a second and a half apart, no longer than a runner takes to go past
    races       the day cut where the camera went quiet for minutes: one race, or one grade's race, each
    subject     the one the photos are for (a brother, a daughter): the user picks a few photos and clicks
                on them; the faces clicked are what they look like, and any face close enough to one of them
                is theirs. Faces the user says are not them push the line back
    rank        in each burst, frames ranked by how sharp the runner is, not the frame: panning blurs the
                background on purpose, so the sharpness of the whole picture says little
    judge       one call to the on-device model per burst: the scene, close-ups of the best few frames and
                what the subject looks like; it says which frame is best and whether the subject is in it
    choose      every burst with the subject gives its best frame; each race gives a few more of its best
    keep        originals at full size, the camera's own record kept and the location taken out
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import numpy as np
from PIL import Image

from . import faces, imaging, local_vlm
from .context import Ctx

BURST_GAP = 1.5     # frames this close are one burst
BURST_SPAN = 3.0    # a burst running longer is cut: a runner takes about this long to go past
RACE_GAP = 180      # a quiet spell this long between bursts may end a race
MAX_RACES = 12
TOP = 3             # frames of each burst the model looks at closely
CLOSE = 2400        # close-ups are cut from a picture this large, read from the original
SPORT_V = 1         # the way bursts are read; a reading made another way is done again
SOFT_RUNNER = 0.35  # a runner's face this much less detailed than the burst's best counts as soft
MATCH = 0.42        # a face this close to one the user clicked is the subject (OpenCV gives 0.363 for one pair)
FLAWS = ["閉眼", "跑者被切到", "被擋住", "背對鏡頭", "模糊", "對焦在背景", "太暗"]
FOCUS = ("sharp", "soft", "blurry")
SUBJECT = ("main", "present", "absent", "unknown")
GENTLE = ("這是運動會比賽的照片，要自己留存或當作品：保留動感和現場的光線。追焦時背景被拉成線條是刻意的，不要當成問題去修，"
          "也不要為了構圖裁掉跑者的手腳；可以修正曝光、白平衡和水平，暗部稍微拉起來，顏色自然就好。")  # fmt: skip


# ----------------------------------------------------------------------- times


def subsec_ts(path: Path, taken_ts: float | None) -> float | None:
    """The capture time with the fraction of a second the camera wrote down (SubSecTimeOriginal)."""
    if taken_ts is None:
        return None
    digits = ""
    try:
        if imaging.is_raw(Path(path)):
            import exifread

            with open(path, "rb") as f:
                tags = exifread.process_file(f, details=False, stop_tag="SubSecTimeOriginal")
            t = tags.get("EXIF SubSecTimeOriginal") or tags.get("EXIF SubSecTime")
            digits = str(t.values if t is not None else "")
        else:
            with Image.open(path) as im:
                ex = im.getexif()
                sub = ex.get_ifd(0x8769)
                digits = str(sub.get(0x9291) or sub.get(0x9290) or ex.get(0x9290) or "")
    except Exception:
        digits = ""
    digits = "".join(ch for ch in digits if ch.isdigit())[:6]
    return float(taken_ts) + (float("0." + digits) if digits else 0.0)


def read_times(ctx: Ctx, pid: int) -> int:
    """Fills in the precise capture time of photos that do not have it yet."""
    rows = ctx.db.all("SELECT pp.photo_id, p.path, p.taken_ts FROM party_photos pp JOIN photos p ON p.id=pp.photo_id "
                      "WHERE pp.party_id=? AND pp.ts IS NULL AND p.taken_ts IS NOT NULL", (pid,))  # fmt: skip
    if not rows:
        return 0
    with ctx.db.tx() as c:
        for r in rows:
            c.execute("UPDATE party_photos SET ts=? WHERE party_id=? AND photo_id=?", (subsec_ts(Path(r["path"]), r["taken_ts"]), pid, r["photo_id"]))
    return len(rows)


def _t(r: dict) -> float | None:
    return r["ts"] if r.get("ts") is not None else r.get("taken_ts")


# ---------------------------------------------------------------------- bursts


def bursts(rows: list[dict]) -> list[list[dict]]:
    """Rows in shooting order, cut into bursts."""
    out: list[list[dict]] = []
    for r in rows:
        t = _t(r)
        cur = out[-1] if out else None
        if cur and t is not None and _t(cur[-1]) is not None and t - _t(cur[-1]) <= BURST_GAP and t - _t(cur[0]) <= BURST_SPAN:
            cur.append(r)
        else:
            out.append([r])
    return out


def race_bounds(rows: list[dict]) -> list[int]:
    """Where the races start, as indices into rows: cut between bursts, never inside one."""
    from .party import split

    bs = bursts(rows)
    starts, i = [], 0
    for b in bs:
        starts.append(i)
        i += len(b)
    cut = split([_t(b[0]) for b in bs], RACE_GAP, MAX_RACES, min_size=2)
    return [starts[k] for k in cut]


def index(rows: list[dict]) -> tuple[list[list[dict]], dict[int, int]]:
    bs = bursts(rows)
    return bs, {r["photo_id"]: i for i, b in enumerate(bs) for r in b}


# --------------------------------------------------------------------- subject


def subject_of(ctx: Ctx, spec: dict) -> dict | None:
    """The person the photos are for, if the user said who."""
    if not spec.get("subject"):
        return None
    r = ctx.db.one("SELECT id, name FROM people WHERE id=?", (spec["subject"],))
    return dict(r) if r else None


def subject_name(ctx: Ctx, spec: dict) -> str:
    if spec.get("who"):
        return spec["who"]
    s = subject_of(ctx, spec)
    return (s and s["name"]) or "主角"


def resolve(ctx: Ctx, ref: dict) -> dict | None:
    """The face the user meant by clicking there: on the face, or on the body below it."""
    best, gap = None, 1e9
    for f in ctx.db.all("SELECT id, photo_id, x, y, w, h, px, emb FROM faces WHERE photo_id=?", (ref["photo_id"],)):
        cx, cy = f["x"] + f["w"] / 2, f["y"] + f["h"] / 2
        if abs(ref["x"] - cx) <= max(1.2 * f["w"], 0.03) and f["y"] - 0.5 * f["h"] <= ref["y"] <= f["y"] + 6 * f["h"]:
            d = (ref["x"] - cx) ** 2 + (ref["y"] - cy) ** 2
            if d < gap:
                best, gap = dict(f), d
    return best


def match(cands: list[tuple[int, np.ndarray]], pos: list[np.ndarray], neg: list[np.ndarray]) -> dict[int, float]:
    """Faces close enough to one the user clicked, and closer to it than to any the user said is someone else."""
    if not pos or not cands:
        return {}
    m = np.stack([v for _, v in cands])
    p = (m @ np.stack(pos).T).max(1)
    n = (m @ np.stack(neg).T).max(1) if neg else np.full(len(cands), -1.0)
    return {fid: round(float(a), 3) for (fid, _), a, b in zip(cands, p, n) if a >= MATCH and a > b}


def subject_faces(ctx: Ctx, spec: dict, photo_ids: list[int]) -> dict[int, float]:
    """The subject's faces in these photos, each with how close it is to the faces the user clicked (1: clicked)."""
    refs = [f for f in (resolve(ctx, r) for r in spec.get("refs") or []) if f]
    pos = [faces._unit(faces._vec(f["emb"])) for f in refs if f["emb"] is not None]
    nots = set(spec.get("nots") or []) - {f["id"] for f in refs}
    ids = ",".join(str(int(p)) for p in photo_ids) or "NULL"
    rows = ctx.db.all(f"SELECT id, emb, px FROM faces WHERE photo_id IN ({ids}) AND emb IS NOT NULL")
    neg = [faces._unit(faces._vec(r["emb"])) for r in ctx.db.all(f"SELECT emb FROM faces WHERE id IN ({','.join(str(int(i)) for i in nots) or 'NULL'}) AND emb IS NOT NULL")]
    out = match([(r["id"], faces._unit(faces._vec(r["emb"]))) for r in rows if (r["px"] or 0) >= faces.MIN_ID_PX and r["id"] not in nots], pos, neg)
    if not pos and spec.get("subject"):  # no clicks yet: the face group the user named as the subject
        out = {r["id"]: 0.5 for r in ctx.db.all(f"SELECT id FROM faces WHERE photo_id IN ({ids}) AND person_id=?", (spec["subject"],)) if r["id"] not in nots}
    out.update({f["id"]: 1.0 for f in refs})
    return out


def _square(im: Image.Image, cx: float, cy: float, side: float) -> Image.Image:
    W, H = im.size
    side = min(max(side, 64), W, H)
    left, top = min(max(cx - side / 2, 0), W - side), min(max(cy - side / 2, 0), H - side)
    return im.crop((round(left), round(top), round(left + side), round(top + side)))


def reference(ctx: Ctx, spec: dict) -> bytes | None:
    """What the subject looks like, for the model: their best face with some of the body, and the user's clicks."""
    tiles: list[Image.Image] = []
    for ref in spec.get("refs") or []:
        if len(tiles) >= 3:
            break
        r = ctx.db.one("SELECT path FROM photos WHERE id=?", (ref["photo_id"],))
        if not r:
            continue
        try:
            im, _ = imaging.load_image(Path(r["path"]), 1600)
        except OSError:
            continue
        W, H = im.size
        f = resolve(ctx, ref)
        if f:  # the face clicked, and the body below it: the shirt and the number tell as much as the face
            fw = max(f["w"] * W, f["h"] * H)
            tiles.append(_square(im, (f["x"] + f["w"] / 2) * W, (f["y"] + f["h"] / 2) * H + 1.4 * fw, max(fw * 4, 0.25 * min(W, H))))
        else:
            tiles.append(_square(im, ref["x"] * W, ref["y"] * H, 0.35 * min(W, H)))
    s = subject_of(ctx, spec) if not tiles else None
    if s:
        best = next((pe for pe in faces.people(ctx) if pe["id"] == s["id"]), None)
        f = ctx.db.one("SELECT photo_id, x, y, w, h FROM faces WHERE id=?", (best["cover_face"],)) if best else None
        if f:
            try:
                im, _ = imaging.load_image(ctx.preview(f["photo_id"], faces.PREVIEW))
                W, H = im.size
                fw = max(f["w"] * W, f["h"] * H)
                tiles.append(_square(im, (f["x"] + f["w"] / 2) * W, (f["y"] + f["h"] / 2) * H + fw, fw * 3.2))
            except OSError:
                pass
    if not tiles:
        return None
    side = 384
    strip = Image.new("RGB", (side * len(tiles) + 8 * (len(tiles) - 1), side), (255, 255, 255))
    for k, t in enumerate(tiles):
        strip.paste(t.convert("RGB").resize((side, side), Image.Resampling.LANCZOS), (k * (side + 8), 0))
    return imaging.jpeg_bytes(strip, 88)


# ------------------------------------------------------------------------ rank


def rank(bs: list[list[dict]], who: dict[int, list[dict]], subject: dict[int, float]) -> None:
    """Within each burst, how well each frame shows the runner: `_face` (the subject's, else the largest), `_pre` (0-1)."""
    for b in bs:
        for r in b:
            fs = [f for f in who.get(r["photo_id"], []) if f["sharp"] is not None]
            mine = [f for f in fs if f["id"] in subject]
            r["_face"] = max(mine or fs, key=lambda f: f["px"], default=None)
            r["_subject_face"] = bool(mine)
            r["_face_ids"] = [f["id"] for f in who.get(r["photo_id"], [])]
        acts = [r["_face"]["sharp"] for r in b if r["_face"] and r["_face"]["px"] >= 24]
        top = max(acts) if acts else 0
        sizes = [r["_face"]["px"] for r in b if r["_face"]]
        big = max(sizes) if sizes else 0
        sharp = max((r["sharp"] or 0) for r in b) or 1
        for r in b:
            f = r["_face"]
            if acts and f and f["px"] >= 24:
                rel = f["sharp"] / top if top else 0
            elif acts:
                rel = 0.3  # others in this burst show a face and this one does not: turned away, hidden or too blurred to find
            else:
                rel = (r["sharp"] or 0) / sharp  # no face anywhere: the sharpest part of each frame (see quality.analyze)
            r["_rel"] = rel
            r["_soft"] = bool(acts) and len(acts) >= 2 and f is not None and f["px"] >= 24 and rel < SOFT_RUNNER
            r["_pre"] = round(0.75 * rel + 0.25 * ((f["px"] / big) if f and big else 0.5), 3)


def worth(b: list[dict]) -> float:
    """How promising a burst is before the model sees it: a runner close enough to fill the frame, and sharp."""
    face = max((r["_face"]["px"] for r in b if r["_face"]), default=0)
    return 0.5 * max((r["sharp"] or 0) for r in b) + 50 * min(face / 120, 1.0)


def current(lk: dict | None) -> bool:
    return bool(lk) and lk.get("sport") == SPORT_V


def measure(ctx: Ctx, p: dict, rows: list[dict], who: dict[int, list[dict]] | None = None) -> list[list[dict]]:
    """Adds `blur`, `ok`, `s`, `cand` and the burst to each row; the same keys party.measure gives, judged per burst."""
    who = who if who is not None else faces.in_photos(ctx, [r["photo_id"] for r in rows])
    bs = bursts(rows)
    rank(bs, who, subject_faces(ctx, p["spec"], [r["photo_id"] for r in rows]))
    for i, b in enumerate(bs):
        for r in b:
            lk = r.get("look") if current(r.get("look")) else None
            r["burst"] = i
            r["cand"] = bool(lk) and not lk.get("skipped")
            focus = lk.get("focus") if r["cand"] else None
            soft = r["_soft"]
            if focus == "blurry" or (soft and focus != "sharp"):
                r["blur"] = "blurry"
            elif focus == "soft" or soft:
                r["blur"] = "soft"
            else:
                r["blur"] = "sharp"
            r["measured_soft"] = soft
            r["ok"] = r["blur"] != "blurry" and not (r["cand"] and lk.get("eyes_closed"))
            r["s"] = score(r)
    return bs


def score(r: dict) -> float:
    lk = r.get("look") if current(r.get("look")) else None
    blur = {"soft": 12, "blurry": 40}.get(r.get("blur"), 0)
    pre = r.get("_pre", 0.5)
    if not lk or lk.get("skipped"):
        return round(max(100 * (0.25 + 0.5 * pre) - blur, 0.0), 1)
    s = 100 * (0.45 * (lk["moment"] - 1) / 4 + 0.35 * pre + 0.2 * {"sharp": 1.0, "soft": 0.5}.get(lk["focus"], 0.0))
    s += 12 if lk.get("best") else 0
    s -= 25 if lk.get("eyes_closed") else 0
    s -= blur + 8 * len([f for f in lk.get("flaws", []) if f not in ("閉眼", "模糊")][:2])
    return round(min(max(s, 0.0), 100.0), 1)


def subject_bursts(p: dict, bs: list[list[dict]]) -> set[int]:
    """Bursts the subject is in: their face was found, the user clicked on them there, or the model saw them."""
    refs = {ref["photo_id"] for ref in p["spec"].get("refs") or []}
    out = set()
    for i, b in enumerate(bs):
        for r in b:
            lk = r.get("look") if current(r.get("look")) else {}
            if r.get("_subject_face") or r["photo_id"] in refs or (lk or {}).get("subject") in ("main", "present"):
                out.add(i)
                break
    return out


# ----------------------------------------------------------------------- judge


SYSTEM = ("你在幫忙從運動會賽跑（例如大隊接力）的高速連拍裡挑照片，照片是要自己留存或當作品的。拍的人用追焦：相機跟著跑者移動，"
          "背景被拉成流動的線條是刻意的效果，不是模糊。判斷清不清楚只看跑者本身（臉、身體、手腳）。只輸出 JSON，用繁體中文。")  # fmt: skip
SCHEMA = {
    "type": "object",
    "properties": {
        "frames": {"type": "array", "items": {"type": "object", "properties": {
            "no": {"type": "integer"}, "focus": {"type": "string", "enum": list(FOCUS)}, "eyes_closed": {"type": "boolean"},
            "moment": {"type": "integer"}, "flaws": {"type": "array", "items": {"type": "string", "enum": FLAWS}}},
            "required": ["no", "focus", "eyes_closed", "moment", "flaws"]}},
        "best": {"type": "integer"},
        "subject": {"type": "string", "enum": list(SUBJECT)},
        "caption": {"type": "string"},
    },
    "required": ["frames", "best", "subject", "caption"],
}  # fmt: skip


def ask(n: int, with_ref: bool, name: str) -> str:
    ref = (f"最後一張是{name}的樣子（臉和身上的衣服），用來判斷這一串有沒有拍到{name}。\n" if with_ref else "")
    return (f"第 1 張是這一串連拍裡的一張全景，讓你知道場面。第 2 到第 {n + 1} 張是同一串裡的 {n} 張候選，各自從原圖放大到主要的跑者，"
            f"編號 1 到 {n}。\n{ref}請回答：\n"
            "- frames：每張候選一筆，no 是編號\n"
            "  - focus：跑者本身清不清楚。sharp 清楚；soft 略軟；blurry 糊掉（跑者被拖出殘影、對焦在背景或旁人）。背景被拉成線條不算模糊\n"
            "  - eyes_closed：主要的跑者有沒有閉眼\n"
            "  - moment：動作好不好看，1 到 5。腳騰空、奮力的表情、交棒或衝線的瞬間高；被擋住、背對、動作卡住、只拍到背影低\n"
            "  - flaws：有的問題，沒有就給空陣列\n"
            f"- best：{n} 張裡最好的一張的編號，清楚優先，再看動作\n"
            + (f"- subject：{name}在不在這一串裡。main 是畫面主要的跑者；present 有拍到但不是主角；absent 沒有拍到\n" if with_ref
               else "- subject：沒有給主角的樣子，回答 unknown\n")
            + "- caption：一句話描述畫面，30 個字以內，不要猜名字")  # fmt: skip


def close_up(r: dict) -> bytes:
    """The runner at close to full detail: around their face and down the body, or the middle of the frame."""
    im, _ = imaging.load_image(Path(r["path"]), CLOSE)
    W, H = im.size
    f = r.get("_face")
    if f:
        fw = max(f["w"] * W, f["h"] * H)
        crop = _square(im, (f["x"] + f["w"] / 2) * W, (f["y"] + f["h"] / 2) * H + 1.6 * fw, max(fw * 5, 256))
    else:
        crop = _square(im, W / 2, H / 2, 0.55 * min(W, H))
    return imaging.jpeg_bytes(imaging.resized(crop.convert("RGB"), 640), 90)


def _clean(d: dict, top: list[dict]) -> tuple[dict[int, dict], str, str]:
    def n(v, default=3):
        try:
            return int(min(max(int(v), 1), 5))
        except (TypeError, ValueError):
            return default

    subject = d.get("subject") if d.get("subject") in SUBJECT else "unknown"
    caption = str(d.get("caption") or "").strip()[:60]
    try:
        best = int(d.get("best"))
    except (TypeError, ValueError):
        best = 0
    out = {}
    for f in d.get("frames") or []:
        try:
            k = int(f.get("no"))
        except (TypeError, ValueError, AttributeError):
            continue
        if not 1 <= k <= len(top) or top[k - 1]["photo_id"] in out:
            continue
        flaws = [x for x in (f.get("flaws") or []) if x in FLAWS][:4]
        focus = f.get("focus") if f.get("focus") in FOCUS else "soft"
        if "模糊" in flaws or "對焦在背景" in flaws:
            focus = "blurry"
        moment = n(f.get("moment"))
        out[top[k - 1]["photo_id"]] = {"v": 2, "sport": SPORT_V, "focus": focus, "eyes_closed": bool(f.get("eyes_closed")), "moment": moment,
                                       "flaws": flaws, "best": k == best, "subject": subject, "caption": caption,
                                       # the keys a party reading has, so the rest of party.py reads it as it is
                                       "people": 1, "kind": "candid", "faces": 3, "share": moment}  # fmt: skip
    return out, subject, caption


def plan(p: dict, bs: list[list[dict]], race: list[int], redo: bool) -> list[int]:
    """Which bursts the model reads, the subject's races first. A race without the subject: only its best few."""
    spec = p["spec"]
    subj = subject_bursts(p, bs)
    subj_races = {race[i] for i in subj}
    looking = bool(spec.get("subject") or spec.get("refs"))  # the user said who: a reading made before that asks again

    def stale(i: int) -> bool:  # not read the current way, or read before the user said who the subject is
        return any(not current(r.get("look")) or (looking and r["look"].get("subject") == "unknown") for r in bs[i])

    out = []
    for k in sorted(set(race), key=lambda k: (k not in subj_races, k)):
        idx = [i for i in range(len(bs)) if race[i] == k]
        if k in subj_races or (looking and not subj_races):
            take = idx  # the subject may be in any of these, seen by the model even where their face was not found
        else:
            take = sorted(idx, key=lambda i: -worth(bs[i]))[: max(3 * spec["others"], 4) if spec["others"] else 0]
        out += [i for i in take if redo or stale(i)]
    return out


def race_of(rows: list[dict], segments: list[dict], bs: list[list[dict]]) -> list[int]:
    from .party import _part_of

    part = _part_of(rows, segments) if segments else {r["photo_id"]: 0 for r in rows}
    return [part[b[0]["photo_id"]] for b in bs]


def judge(ctx: Ctx, pid: int, progress=lambda done, total, msg: None, cancelled=lambda: False, redo: bool = False) -> dict:
    """The on-device model reads the bursts that matter, one call each. Photos go to the local model only."""
    from .party import _rows, get

    p = get(ctx, pid)
    rows = _rows(ctx, pid)
    who = faces.in_photos(ctx, [r["photo_id"] for r in rows])
    bs = bursts(rows)
    rank(bs, who, subject_faces(ctx, p["spec"], [r["photo_id"] for r in rows]))
    race = race_of(rows, p["segments"] or [], bs)
    todo = plan(p, bs, race, redo)
    ref = reference(ctx, p["spec"])
    name = subject_name(ctx, p["spec"])
    vlm = local_vlm.LocalVLM(ctx.settings.local, role="judge")
    px = ctx.settings.local.image_px
    n = failed = 0
    t0 = time.time()
    progress(0, len(todo), f"地端模型看連拍（{vlm.model}，{len(todo)} 串）")
    for i in todo:
        if cancelled():
            break
        b = bs[i]
        top = sorted(b, key=lambda r: -r["_pre"])[:TOP]
        try:
            shots = [ctx.look_bytes(top[0]["photo_id"], px)] + [close_up(r) for r in top] + ([ref] if ref else [])
            looks, subject, caption = _clean(vlm.chat_json(SYSTEM, ask(len(top), ref is not None, name), shots, SCHEMA, max_tokens=700), top)
        except local_vlm.LocalModelError:
            failed += 1
            if failed >= 5 and n == 0:
                raise
            continue
        except OSError:
            failed += 1
            continue
        if not looks:
            failed += 1
            continue
        with ctx.db.tx() as c:
            for r in b:
                lk = looks.get(r["photo_id"]) or {"v": 2, "sport": SPORT_V, "skipped": True, "subject": subject, "caption": caption}
                c.execute("UPDATE party_photos SET look=?, look_model=? WHERE party_id=? AND photo_id=?",
                          (json.dumps(lk, ensure_ascii=False), vlm.model, pid, r["photo_id"]))  # fmt: skip
        n += 1
        progress(n + failed, len(todo), f"地端模型看連拍（{vlm.model}，每串約 {(time.time() - t0) / n:.0f} 秒）")
    return {"bursts": len(bs), "judged": n, "failed": failed, "left": len(todo) - n - failed, "seconds": round(time.time() - t0)}


# ---------------------------------------------------------------------- choose


def choose(ctx: Ctx, pid: int) -> dict:
    """Every burst with the subject gives its best frame; each race gives `others` of its best bursts besides.

    The user's keep and drop win. A burst where the user kept a frame gives no other; a frame the program may pick
    is one the model read, sharp enough and with eyes open (without any reading, the best-ranked frame).
    """
    from .party import _part_of, _rows, chosen_ids, get

    p = get(ctx, pid)
    spec, segs = p["spec"], p["segments"] or []
    before = set(chosen_ids(ctx, pid))
    rows = _rows(ctx, pid)
    if not rows:
        return {"chosen": 0, "added": 0, "removed": len(before), "unread": 0, "held_back": 0, "short": 0, "subject": 0, "bursts": 0}
    who = faces.in_photos(ctx, [r["photo_id"] for r in rows])
    bs = measure(ctx, p, rows, who)
    part = _part_of(rows, segs) if segs else {r["photo_id"]: 0 for r in rows}
    race = [part[b[0]["photo_id"]] for b in bs]
    subj = subject_bursts(p, bs)
    read = any(r["cand"] for r in rows)
    name = subject_name(ctx, spec)
    _, vid, mat = ctx.vectors()
    vrow = {int(v): i for i, v in enumerate(vid)}

    def alike(a: int, b: int) -> bool:
        return a in vrow and b in vrow and float(mat[vrow[a]] @ mat[vrow[b]]) >= 0.95

    chosen: dict[int, str] = {r["photo_id"]: "你留下的" for r in rows if r["mine"] == "keep"}
    best: dict[int, dict] = {}
    unread = short = held = 0
    for i, b in enumerate(bs):
        live = [r for r in b if r["mine"] != "drop"]
        if not live or any(r["mine"] == "keep" for r in b):
            continue
        if read:
            cands = [r for r in live if r["cand"] and r["ok"]]
            if not any(r["cand"] for r in live):
                unread += 1
            held += sum(1 for r in live if r["cand"] and not r["ok"])
        else:
            cands = [r for r in sorted(live, key=lambda r: -r["_pre"])[:1] if r["ok"]]
        if not cands:
            short += i in subj
            continue
        pick = next((r for r in cands if (r["look"] or {}).get("best")), None)
        best[i] = pick if pick and pick["s"] >= max(c["s"] for c in cands) - 15 else max(cands, key=lambda r: r["s"])
    title = lambda k: segs[k]["title"] if k < len(segs) else "這一場"  # noqa: E731
    for i in sorted(subj):
        if i in best:
            chosen[best[i]["photo_id"]] = f"{name}：{title(race[i])}"
    for k in sorted(set(race)):
        mine = sorted((best[i] for i in best if race[i] == k and i not in subj), key=lambda r: -r["s"])
        took = 0
        for r in mine:
            if took >= spec["others"]:
                break
            if r["s"] < 30 or any(alike(r["photo_id"], c) for c in chosen if part.get(c) == k):
                continue
            chosen[r["photo_id"]] = f"「{title(k)}」最好的幾串之一"
            took += 1
    with ctx.db.tx() as c:
        c.execute("UPDATE party_photos SET auto=0, why=NULL WHERE party_id=?", (pid,))
        for ph, why in chosen.items():
            c.execute("UPDATE party_photos SET auto=1, why=? WHERE party_id=? AND photo_id=?", (why, pid, ph))
    after = set(chosen_ids(ctx, pid))
    return {"chosen": len(after), "added": len(after - before), "removed": len(before - after), "unread": unread, "held_back": held,
            "short": short, "subject": len(subj), "bursts": len(bs)}  # fmt: skip


def pick(ctx: Ctx, pid: int, photo_id: int, action: str) -> None:
    """In one burst: `pick` this frame instead of the program's, `none` of this burst at all, or `reset` to the program's."""
    from .party import _rows

    rows = _rows(ctx, pid)
    bs, where = index(rows)
    if photo_id not in where:
        raise KeyError(photo_id)
    ids = [r["photo_id"] for r in bs[where[photo_id]]]
    q = ",".join(str(i) for i in ids)
    with ctx.db.tx() as c:
        if action == "pick":
            c.execute(f"UPDATE party_photos SET mine=NULL, auto=0 WHERE party_id=? AND photo_id IN ({q})", (pid,))
            c.execute("UPDATE party_photos SET mine='keep' WHERE party_id=? AND photo_id=?", (pid, photo_id))
        elif action == "none":
            c.execute(f"UPDATE party_photos SET mine='drop' WHERE party_id=? AND photo_id IN ({q})", (pid,))
        elif action == "reset":
            c.execute(f"UPDATE party_photos SET mine=NULL WHERE party_id=? AND photo_id IN ({q})", (pid,))
        else:
            raise ValueError(action)


def burst_state(ctx: Ctx, p: dict, rows: list[dict], bs: list[list[dict]], shared: set[int]) -> dict:
    """What the page shows for a race day: each burst with its frames in order, the subject and the user's clicks."""
    from .party import _part_of

    segs = p["segments"] or []
    part = _part_of(rows, segs) if segs else {r["photo_id"]: 0 for r in rows}
    subj = subject_bursts(p, bs)
    out = []
    for i, b in enumerate(bs):
        on = [r["photo_id"] for r in b if r["photo_id"] in shared]
        ranked = sorted(b, key=lambda r: -r["s"])
        out.append({"k": i, "part": part[b[0]["photo_id"]], "n": len(b), "subject": i in subj, "frames": [r["photo_id"] for r in b],
                    "shown": on[0] if on else ranked[0]["photo_id"], "shared": len(on), "read": any(r["cand"] for r in b),
                    "dropped": all(r["mine"] == "drop" for r in b)})  # fmt: skip
    s = subject_of(ctx, p["spec"])
    face = None
    if s:
        pe = next((x for x in faces.people(ctx) if x["id"] == s["id"]), None)
        face = pe["cover_face"] if pe else None
    found = subject_faces(ctx, p["spec"], [r["photo_id"] for r in rows])
    where = {fid: r["photo_id"] for r in rows for fid in r.get("_face_ids", [])}
    refs = []
    for ref in p["spec"].get("refs") or []:
        f = resolve(ctx, ref)
        refs.append({**ref, "face_id": f["id"] if f else None, "known": bool(f and f["emb"] is not None)})
    doubt = sorted(((fid, sim) for fid, sim in found.items() if sim < 1.0), key=lambda t: t[1])[:30]  # the least sure first
    return {"bursts": out, "subject": {**s, "face": face} if s else None, "refs": refs, "who": subject_name(ctx, p["spec"]),
            "found": {"faces": len(found), "photos": len({where.get(fid) for fid in found} - {None}), "bursts": len(subj)},
            "review": [{"face_id": fid, "sim": sim} for fid, sim in doubt], "nots": len(p["spec"].get("nots") or []),
            "median_burst": float(np.median([len(b) for b in bs])) if bs else 0}  # fmt: skip
