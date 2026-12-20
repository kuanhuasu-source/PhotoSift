"""Clearing out the obvious misses right after a scan, so every later step works on fewer photos.

    measure     from what the analysis already knows, and a glance at each thumbnail: blurred, too dark,
                blown out, a misfire (all black, all one colour, the ground), and in a burst the frames
                clearly softer than the burst's sharpest. Each reason is `sure` or `doubt`
    check       the on-device model looks at the doubtful ones (and, if asked, every photo for composition):
                is this a photo to throw away, or a silhouette, a night scene, a panning shot meant to look so
    choose      sure ones and the ones the model says to throw away are ticked; the best frame of a burst
                never is, so no burst disappears; photos the user picked, rated or used are never listed
    trash       the ticked originals (and the RAW beside them) go to the system Trash, where they can be put
                back until it is emptied, and leave the library
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import numpy as np

from . import imaging, local_vlm, sport
from .context import Ctx

LABELS = {
    "misfire": ("誤按或拍空", "幾乎全黑、全白或只有一種顏色，通常是誤按、鏡頭蓋或拍到地上。"),
    "burst": ("連拍裡比較糊的", "和同一串最清楚的那張比，明顯比較糊。每串最清楚的那張不會列入。"),
    "blurry": ("模糊", "整張找不到清楚的地方：手震、失焦或被攝體在動。"),
    "dark": ("太暗", "整張很暗、也沒有亮部。夜景或剪影是刻意的話，地端模型會說可以留。"),
    "bright": ("過曝", "大片亮到沒有細節。"),
    "model": ("地端模型認為該刪", "構圖或其他問題：主體被切掉、歪斜、沒有主體、被擋住。"),
}
ORDER = list(LABELS)
PROBLEMS = ["模糊", "手震", "失焦", "太暗", "過曝", "誤按", "主體被切掉", "歪斜", "沒有主體", "被擋住"]
BURST_SURE = 25   # sharpness points (0-100, a log scale) below the burst's sharpest
BURST_DOUBT = 15


def _protected_sql() -> str:
    """Photos never offered for deletion: ones the user picked or rated, and ones used in an exhibition or kept for a gathering."""
    return ("COALESCE(p.flag,'')='pick' OR COALESCE(p.rating,0)>0 OR p.id IN (SELECT photo_id FROM exhibition_works) "
            "OR p.id IN (SELECT photo_id FROM party_photos WHERE mine='keep')")  # fmt: skip


def glance(path: Path) -> dict:
    """The thumbnail's brightness and spread: enough to tell a misfire."""
    im, _ = imaging.load_image(path, 256)
    a = np.asarray(im.convert("L"), dtype=np.float32)
    return {"mean": round(float(a.mean()), 1), "std": round(float(a.std()), 1)}


def reasons(r: dict, g: dict | None, blur_below: float) -> list[dict]:
    """Why a photo might be a miss, each `sure` or `doubt`, from its own measurements."""
    out = []
    flags = r["flags"] if isinstance(r["flags"], list) else json.loads(r["flags"] or "[]")
    sharp = r["sharp"]
    if g and (g["std"] < 8 or g["mean"] < 10 or g["mean"] > 248):
        out.append({"k": "misfire", "level": "sure", "detail": f"亮度 {g['mean']:.0f}、變化 {g['std']:.0f}"})
    elif g and g["std"] < 14 and (sharp or 0) < blur_below:
        out.append({"k": "misfire", "level": "doubt", "detail": "畫面幾乎沒有內容"})
    dim = "underexposed" in flags or "low_contrast" in flags  # few edges to measure: a night scene reads as soft
    if sharp is not None and sharp < 0.6 * blur_below and not dim:
        out.append({"k": "blurry", "level": "sure", "detail": f"清晰度 {sharp:.0f}（門檻 {blur_below:.0f}）"})
    elif sharp is not None and sharp < blur_below:
        out.append({"k": "blurry", "level": "doubt", "detail": f"清晰度 {sharp:.0f}（門檻 {blur_below:.0f}）"})
    if "underexposed" in flags:
        out.append({"k": "dark", "level": "doubt", "detail": "曝光不足，可能是夜景或剪影"})
    if "overexposed" in flags:
        out.append({"k": "bright", "level": "sure" if (r["exposure"] or 100) < 40 else "doubt", "detail": "亮部沒有細節"})
    vlm = r["vlm"] if isinstance(r["vlm"], dict) else json.loads(r["vlm"] or "{}")
    comp = vlm.get("composition")  # 1-10, when the library was annotated
    if isinstance(comp, (int, float)) and not isinstance(comp, bool) and comp <= 3:
        out.append({"k": "model", "level": "doubt", "detail": f"標註時構圖只有 {comp} 分"})
    return out


def scan(ctx: Ctx, progress=lambda done, total, msg: None) -> dict:
    """Measures every photo. What the model and the user said about a photo is kept."""
    rows = [dict(r) for r in ctx.db.all(
        "SELECT p.id photo_id, p.path, p.filename, p.taken_ts, p.sharp, p.exposure, p.flags, p.vlm FROM photos p "
        f"WHERE p.error IS NULL AND NOT ({_protected_sql()}) ORDER BY p.taken_ts, p.filename, p.id")]  # fmt: skip
    blur_below = ctx.settings.analysis.blur_below
    old = {r["photo_id"]: dict(r) for r in ctx.db.all("SELECT * FROM cleanup")}
    found: dict[int, dict] = {}
    for i, r in enumerate(rows):
        if i % 50 == 0:
            progress(i, len(rows), f"找明顯有問題的照片：{i} / {len(rows)}")
        try:
            g = glance(ctx.thumb_path(r["photo_id"])) if ctx.thumb_path(r["photo_id"]).exists() else None
        except OSError:
            g = None
        rs = reasons(r, g, blur_below)
        found[r["photo_id"]] = {"reasons": rs, "protect": False}
    # bursts: frames clearly softer than the sharpest of their burst; the sharpest itself is never offered
    for b in sport.bursts([{**r, "ts": None} for r in rows]):
        if len(b) < 2:
            continue
        best = max(b, key=lambda r: r["sharp"] or 0)
        top = best["sharp"] or 0
        for r in b:
            if r is best:
                found[r["photo_id"]]["protect"] = True
                continue
            gap = top - (r["sharp"] or 0)
            if gap >= BURST_DOUBT:
                found[r["photo_id"]]["reasons"].append({"k": "burst", "level": "sure" if gap >= BURST_SURE else "doubt",
                                                        "detail": f"比最清楚的那張少 {gap:.0f} 分", "best": best["photo_id"]})  # fmt: skip
    now = time.time()
    with ctx.db.tx() as c:
        c.execute("DELETE FROM cleanup WHERE photo_id NOT IN (SELECT id FROM photos)")
        for ph, d in found.items():
            if d["reasons"] or (old.get(ph) or {}).get("model"):
                c.execute("INSERT INTO cleanup(photo_id, reasons, protect, at) VALUES (?,?,?,?) "
                          "ON CONFLICT(photo_id) DO UPDATE SET reasons=excluded.reasons, protect=excluded.protect, at=excluded.at",
                          (ph, json.dumps(d["reasons"], ensure_ascii=False), int(d["protect"]), now))  # fmt: skip
            elif ph in old:
                c.execute("DELETE FROM cleanup WHERE photo_id=?", (ph,))
        protected = ctx.db.all(f"SELECT p.id FROM photos p WHERE {_protected_sql()}")
        c.executemany("DELETE FROM cleanup WHERE photo_id=?", [(r["id"],) for r in protected])
    progress(len(rows), len(rows), "完成")
    st = state(ctx)
    return {"photos": len(rows), "listed": st["listed"], "selected": st["selected"], "doubt": st["to_check"]}


# ----------------------------------------------------------------------- model

SYSTEM = ("你在幫攝影的人清理剛拍完的照片，找出明顯該刪掉的。只有真的沒有保留價值的才說要刪：糊到看不清主體、誤按、"
          "黑到或亮到看不出內容、主體被切掉一大半、沒有主體。刻意的拍法要留：剪影、夜景、低調、高調、長曝光、"
          "追焦（背景被拉成線條、主體清楚）、淺景深（背景糊、主體清楚）、動態模糊的創意。只輸出 JSON，用繁體中文。")  # fmt: skip
SCHEMA = {
    "type": "object",
    "properties": {
        "delete": {"type": "boolean"},
        "problems": {"type": "array", "items": {"type": "string", "enum": PROBLEMS}},
        "intended": {"type": "boolean"},
        "why": {"type": "string"},
    },
    "required": ["delete", "problems", "intended", "why"],
}
ASK = ("這張照片該不該刪？\n- delete：明顯沒有保留價值就 true\n- problems：看得到的問題，沒有就給空陣列\n"
       "- intended：暗、亮、糊是不是刻意的拍法\n- why：一句話，20 個字以內")  # fmt: skip


def _clean(d: dict) -> dict:
    problems = [p for p in (d.get("problems") or []) if p in PROBLEMS][:4]
    intended = bool(d.get("intended"))
    return {"delete": bool(d.get("delete")) and not intended, "problems": problems, "intended": intended, "why": str(d.get("why") or "").strip()[:40]}


def to_check(ctx: Ctx, everything: bool = False) -> list[int]:
    """Doubtful photos the model has not looked at; with `everything`, every photo it has not looked at, for composition."""
    if everything:
        return [r["id"] for r in ctx.db.all(
            "SELECT p.id FROM photos p LEFT JOIN cleanup c ON c.photo_id=p.id "
            f"WHERE p.error IS NULL AND c.model IS NULL AND NOT ({_protected_sql()}) ORDER BY p.taken_ts, p.id")]  # fmt: skip
    out = []
    for r in ctx.db.all("SELECT photo_id, reasons FROM cleanup WHERE model IS NULL AND protect=0 AND sel IS NULL"):
        rs = json.loads(r["reasons"] or "[]")
        if any(x["level"] == "doubt" for x in rs) and not any(x["level"] == "sure" for x in rs):
            out.append(r["photo_id"])  # sure already, the best of a burst, or decided by the user: nothing to ask
    return out


def check(ctx: Ctx, progress=lambda done, total, msg: None, cancelled=lambda: False, everything: bool = False) -> dict:
    """The on-device model looks at each photo still in doubt. Photos go to the local model only."""
    todo = to_check(ctx, everything)
    vlm = local_vlm.LocalVLM(ctx.settings.local, role="annotator")
    px = ctx.settings.local.image_px
    n = failed = 0
    t0 = time.time()
    progress(0, len(todo), f"地端模型看可疑的照片（{vlm.model}，{len(todo)} 張）")
    for ph in todo:
        if cancelled():
            break
        try:
            d = _clean(vlm.chat_json(SYSTEM, ASK, [ctx.look_bytes(ph, px)], SCHEMA, max_tokens=300))
        except local_vlm.LocalModelError:
            failed += 1
            if failed >= 5 and n == 0:
                raise
            continue
        except OSError:
            failed += 1
            continue
        ctx.db.run("INSERT INTO cleanup(photo_id, reasons, protect, at, model, model_name) VALUES (?, '[]', 0, ?, ?, ?) "
                   "ON CONFLICT(photo_id) DO UPDATE SET model=excluded.model, model_name=excluded.model_name",
                   (ph, time.time(), json.dumps(d, ensure_ascii=False), vlm.model))  # fmt: skip
        n += 1
        progress(n + failed, len(todo), f"地端模型看可疑的照片（{vlm.model}，每張約 {(time.time() - t0) / n:.0f} 秒）")
    st = state(ctx)
    return {"checked": n, "failed": failed, "left": len(todo) - n - failed, "selected": st["selected"], "listed": st["listed"]}


# ---------------------------------------------------------------------- choose


def chosen(r: dict) -> bool:
    """Ticked for the Trash: the user's word, else sure (or the model says so), never a burst's best frame."""
    if r["sel"] is not None:
        return bool(r["sel"])
    if r["protect"]:
        return False
    if r["model"] is not None:
        return r["model"]["delete"]
    return any(x["level"] == "sure" for x in r["reasons"])


def _rows(ctx: Ctx) -> list[dict]:
    out = []
    for r in ctx.db.all("SELECT c.*, p.filename, p.taken_ts, p.size, p.raw_path FROM cleanup c JOIN photos p ON p.id=c.photo_id "
                        "ORDER BY p.taken_ts, p.filename, p.id"):  # fmt: skip
        d = dict(r)
        d["reasons"] = json.loads(d["reasons"] or "[]")
        d["model"] = json.loads(d["model"]) if d["model"] else None
        if not d["reasons"] and not (d["model"] and (d["model"]["delete"] or d["model"]["problems"])):
            continue  # looked at for composition and found fine
        out.append(d)
    return out


def _group(r: dict) -> str:
    keys = {x["k"] for x in r["reasons"]}
    for k in ORDER:
        if k in keys:
            return k
    return "model"


def state(ctx: Ctx) -> dict:
    rows = _rows(ctx)
    groups = {k: [] for k in ORDER}
    selected = size = 0
    for r in rows:
        on = chosen(r)
        selected += on
        size += (r["size"] or 0) if on else 0
        groups[_group(r)].append({"photo_id": r["photo_id"], "file": r["filename"], "reasons": r["reasons"], "model": r["model"], "protect": bool(r["protect"]),
                                  "sel": r["sel"], "on": on, "doubt": not on and r["model"] is None and any(x["level"] == "doubt" for x in r["reasons"])})  # fmt: skip
    total = ctx.db.val("SELECT COUNT(*) FROM photos WHERE error IS NULL")
    unlooked = ctx.db.val(f"SELECT COUNT(*) FROM photos p LEFT JOIN cleanup c ON c.photo_id=p.id WHERE p.error IS NULL AND c.model IS NULL AND NOT ({_protected_sql()})")
    return {"groups": [{"k": k, "label": LABELS[k][0], "desc": LABELS[k][1], "items": groups[k]} for k in ORDER if groups[k]],
            "listed": len(rows), "selected": selected, "bytes": size, "to_check": len(to_check(ctx)), "unlooked": unlooked, "total": total,
            "scanned_at": ctx.db.val("SELECT MAX(at) FROM cleanup")}  # fmt: skip


def decide(ctx: Ctx, ids: list[int], sel: bool | None) -> None:
    v = None if sel is None else int(bool(sel))
    with ctx.db.tx() as c:
        c.executemany("UPDATE cleanup SET sel=? WHERE photo_id=?", [(v, int(i)) for i in ids])


# ----------------------------------------------------------------------- trash


def _trash(path: Path) -> None:
    from send2trash import send2trash

    send2trash(str(path))


def trash(ctx: Ctx, progress=lambda done, total, msg: None) -> dict:
    """The ticked photos go to the system Trash with the RAW beside them, and leave the library."""
    rows = [r for r in _rows(ctx) if chosen(r)]
    safe = {r["id"] for r in ctx.db.all(f"SELECT p.id FROM photos p WHERE {_protected_sql()}")}
    done, size, failed = [], 0, []
    for i, r in enumerate(rows):
        if r["photo_id"] in safe:
            continue
        progress(i, len(rows), f"移到垃圾桶：{i} / {len(rows)}")
        path = Path(ctx.db.val("SELECT path FROM photos WHERE id=?", (r["photo_id"],)))
        try:
            if path.exists():
                _trash(path)
            if r["raw_path"] and Path(r["raw_path"]).exists():
                _trash(Path(r["raw_path"]))
        except Exception as e:  # noqa: BLE001 - one file that cannot be moved does not stop the rest
            failed.append({"file": r["filename"], "error": str(e)[:200]})
            continue
        done.append(r["photo_id"])
        size += r["size"] or 0
    with ctx.db.tx() as c:
        c.executemany("DELETE FROM photos WHERE id=?", [(ph,) for ph in done])
    for ph in done:
        ctx.drop_cached(ph)
    ctx.bump()
    progress(len(rows), len(rows), "完成")
    return {"trashed": len(done), "bytes": size, "failed": failed}
