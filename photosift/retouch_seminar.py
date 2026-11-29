"""A retouching seminar: the on-device model and external models each edit the same photos, and the results are judged.

    propose   the on-device model decides an edit for each photo; so does every teacher
    judge     every version, the untouched photo among them, is scored without saying whose it is:
              by the teachers, and by the on-device model too
    advice    the lead teacher is shown what the on-device model did and how each version scored,
              and writes it advice on retouching
    notebook  the on-device model adds what it learned to its retouching notebook
    retest    it edits the same photos again with the new notebook; did its edits move toward the
              versions that scored best?

Whether an edit helped is not a matter of opinion here: the edited photo either scores higher than the
untouched one, in a blind comparison, or it does not. Leaving a photo alone is one of the versions, so
"this needed no editing" can win.

The versions are kept. Any of them can be adopted as the photo's edit afterwards, by the user.
"""

from __future__ import annotations

import json
import random
import statistics
import time

from . import cloud, editing, imaging, local_vlm, notebook, retouch, seminar
from .cloud import CloudError, Img, estimate_image_tokens
from .context import Ctx

KIND = "retouch"
DEFAULT_PHOTOS, MAX_PHOTOS = 6, 8
EVAL_PX = 768  # what the judges are sent: tone and colour show at this size, and it costs under half of 1024
DIMS = seminar.DIMS
# Said to everyone who proposes an edit in a seminar, the on-device model included. Asked only to "edit with
# restraint", nobody cropped: the first real session had 16 versions and not one crop. What the user wants from
# a crop is narrow: a passer-by or clutter at an edge or corner taken out, so the photo is cleaner. So that is
# all this asks about. It does not ask for tighter framing, and a photo with clean edges is to be left alone.
FRAMING = (
    "另外請看一下畫面的四個邊和四個角，有沒有多餘的東西可以靠裁切拿掉，讓照片乾淨一點：\n"
    "- 可以裁掉的：闖進邊緣的路人、被畫面切到一半的人或物、雜物、搶眼的亮點或招牌。也就是和主體無關、又剛好在邊上的東西。\n"
    "- 裁到那樣東西離開畫面就好，裁得越少越好。不能切到主體，也不要讓主體因此貼著邊。\n"
    "- 干擾物在畫面中間、靠裁切拿不掉的，就不要裁。不要為了放大主體或改變構圖而裁。\n"
    "- 邊緣本來就乾淨的照片不需要裁切，維持 0、0、100、100。這很正常，不必為了裁而裁。\n"
    "- 裁切和曝光、顏色是分開的決定：曝光和顏色都不用動的照片，也可以只裁掉邊上的雜物。\n"
    "有裁切的話，在 summary 說明裁掉的是什麼。"
)

EDIT_PROPS = {"id": {"type": "integer"}, **retouch.ADJUST_PROPS, "summary": {"type": "string"}}
PROPOSE_SCHEMA = {
    "type": "object",
    "properties": {"edits": {"type": "array", "items": {"type": "object", "properties": EDIT_PROPS, "required": list(EDIT_PROPS),
                                                       "additionalProperties": False}}},
    "required": ["edits"],
    "additionalProperties": False,
}  # fmt: skip
SCORE_PROPS = {"no": {"type": "integer"}, **{k: {"type": "integer"} for k, _ in DIMS}, "note": {"type": "string"}}
JUDGE_SCHEMA = {
    "type": "object",
    "properties": {"reviews": {"type": "array", "items": {"type": "object", "properties": SCORE_PROPS, "required": list(SCORE_PROPS),
                                                         "additionalProperties": False}}},
    "required": ["reviews"],
    "additionalProperties": False,
}  # fmt: skip
ADVICE_SCHEMA = {
    "type": "object",
    "properties": {k: v for k, v in seminar.ADVICE_SCHEMA["properties"].items() if k != "copying"},
    "required": ["summary", "did_well", "habits", "rules"],
    "additionalProperties": False,
}
RULE_ASK = (
    "- rules：3～6 條可以直接照著做的後製原則，每條有三個欄位。\n"
    "  rule：原則本身，一句話，60 個字以內。寫「什麼樣的照片該動哪一項、往哪個方向」，或「什麼情況不要動」，條件要寫清楚。"
    "不要寫數值或幅度（幅度由程式量測決定），不要提到這次的特定照片。\n"
    "  applies：這條原則適用的照片類型，用中文，例如「逆光、主體在暗部的照片」「陰天的風景」；對所有照片都適用就寫「所有照片」。"
    "真正對所有照片都適用的最多兩條，其餘請指明類型。\n"
    "  applies_en：用一句英文描述那類照片的畫面，例如 a backlit photo with the subject in shadow，程式會拿它比對照片；"
    "所有照片都適用就留空字串。\n"
)


# -------------------------------------------------------------------- photos


def studied(ctx: Ctx) -> dict[int, int]:
    """How many retouching seminars each photo has been through."""
    seen: dict[int, int] = {}
    for r in ctx.db.all("SELECT photo_ids FROM retouch_sessions"):
        for pid in json.loads(r["photo_ids"]):
            seen[pid] = seen.get(pid, 0) + 1
    return seen


def candidates(ctx: Ctx, n: int = DEFAULT_PHOTOS) -> list[int]:
    """The user's picks, one frame per burst: never retouched in a seminar first, and ones without an edit before ones with."""
    seen = studied(ctx)
    rows = ctx.db.all(
        "SELECT p.id, p.group_id, p.rating, p.taken_ts, (SELECT e.recipe IS NOT NULL FROM edits e WHERE e.photo_id=p.id) edited "
        "FROM photos p WHERE p.flag='pick' AND p.error IS NULL")  # fmt: skip
    rows.sort(key=lambda r: (seen.get(r["id"], 0), bool(r["edited"]), -(r["rating"] or 0), -(r["taken_ts"] or 0)))
    out, groups = [], set()
    for r in rows:
        if r["group_id"] is not None and r["group_id"] in groups:
            continue
        groups.add(r["group_id"])
        out.append(r["id"])
        if len(out) >= max(1, min(n, MAX_PHOTOS)):
            break
    return out


def choices(ctx: Ctx, source: str = "picks", limit: int = 240) -> list[dict]:
    """Photos to choose from by hand, each with how often it has been through a retouching seminar."""
    seen = studied(ctx)
    where = "p.flag='pick'" if source == "picks" else "p.is_best=1 AND COALESCE(p.flag,'') != 'reject'"
    rows = ctx.db.all(
        "SELECT p.id, p.flag, p.caption, p.rating, COALESCE(p.vlm_score, p.prefilter, 0) score, "
        f"(SELECT e.recipe IS NOT NULL FROM edits e WHERE e.photo_id=p.id) edited FROM photos p WHERE p.error IS NULL AND {where}")
    rows.sort(key=lambda r: (seen.get(r["id"], 0) > 0, r["flag"] != "pick", -(r["rating"] or 0), -(r["score"] or 0), r["id"]))
    return [{"photo_id": r["id"], "studied": seen.get(r["id"], 0), "picked": r["flag"] == "pick", "caption": r["caption"] or "",
             "edited": bool(r["edited"])} for r in rows[:limit]]  # fmt: skip


def _valid(ctx: Ctx, photo_ids: list[int]) -> list[int]:
    want = list(dict.fromkeys(int(i) for i in photo_ids))[:MAX_PHOTOS]
    have = {r["id"] for r in ctx.db.all(f"SELECT id FROM photos WHERE error IS NULL AND id IN ({','.join('?' * len(want))})", tuple(want))} if want else set()
    return [i for i in want if i in have]


def outgoing(ctx: Ctx, n: int = DEFAULT_PHOTOS, photo_ids: list[int] | None = None) -> dict:
    """What a retouching seminar would send out and roughly what it costs."""
    ids = _valid(ctx, photo_ids) if photo_ids else candidates(ctx, n)
    k = len(ids)
    teachers = seminar._panel(ctx)
    versions = 2 + len(teachers)  # the untouched photo, the on-device model's edit, one from each teacher
    propose = k * (estimate_image_tokens(ctx.settings.cloud.image_px) + 80) + 600 + k * 150
    judge = k * versions * (estimate_image_tokens(EVAL_PX) + 20) + 500 + k * versions * 70
    for t in teachers:
        t["est_tokens"] = (propose + judge) if k else 0
    lead = next((t for t in teachers if t["ready"]), None)
    if lead and k:
        lead["est_tokens"] += k * 450 + 3000
        lead["lead"] = True
    seen = studied(ctx)
    picks = [r["id"] for r in ctx.db.all("SELECT id FROM photos WHERE flag='pick' AND error IS NULL")]
    return {"photo_ids": ids, "studied": {str(i): seen.get(i, 0) for i in ids}, "fresh": sum(1 for i in ids if not seen.get(i)),
            "picks": len(picks), "picks_fresh": sum(1 for i in picks if not seen.get(i)), "chosen": bool(photo_ids),
            "teachers": teachers, "image_px": ctx.settings.cloud.image_px, "eval_px": EVAL_PX,
            "est_tokens": sum(t["est_tokens"] for t in teachers if t["ready"])}  # fmt: skip


# ----------------------------------------------------------------------- run


def _scores(d: dict) -> dict:
    return {**{k: local_vlm.clamp_score(d.get(k)) for k, _ in DIMS}, "note": str(d.get("note", "")).strip()[:200]}


def _mean(rows: list[dict]) -> dict | None:
    return {k: round(sum(r[k] for r in rows) / len(rows), 2) for k, _ in DIMS} if rows else None


def _target(p: dict) -> dict:
    """The edit that scored best for a photo; nothing at all when the untouched photo won."""
    return p["versions"][p["best"]]["recipe"]


def run(ctx: Ctx, photo_ids: list[int] | None = None, n: int = DEFAULT_PHOTOS, progress=lambda done, total, msg: None,
        cancelled=lambda: False) -> dict:  # fmt: skip
    """One whole retouching seminar. Returns a summary; the full record is stored."""
    ids = _valid(ctx, photo_ids) if photo_ids else candidates(ctx, n)
    if len(ids) < 2:
        raise ValueError("至少要兩張照片。請先在圖庫挑選幾張（在照片上按 P），或自己選照片。")
    vlm = local_vlm.LocalVLM(ctx.settings.local, role="judge")
    teachers = seminar._panel(ctx)
    for t in teachers:
        try:
            t["prov"] = cloud.build(ctx.settings, t)
        except Exception as e:
            t["error"] = str(e)[:300]
    seminar._live(teachers)
    before = notebook.current(ctx, KIND)
    px_local, px_cloud = ctx.settings.local.image_px, ctx.settings.cloud.image_px
    total = len(ids) * (4 + len(teachers)) + 4
    done = 0

    def step(msg: str):
        nonlocal done
        if cancelled():
            return False
        progress(min(done, total - 1), total, msg)
        done += 1
        return True

    # propose: the on-device model, with the retouching notebook it has so far
    bases, stats, rec = {}, {}, {}
    for pid in ids:
        if not step("地端模型決定每張照片的後製"):
            return {"cancelled": True}
        try:
            base = retouch.base_image(ctx, pid)
            st = retouch.photo_stats(ctx, pid, base)
            d, recipe, _ = retouch.propose_local(ctx, vlm, pid, base, st, rounds=1, note=FRAMING)
        except (local_vlm.LocalModelError, OSError):
            if not rec and pid == ids[-1]:
                raise local_vlm.LocalModelError("地端模型沒有替任何一張照片提出後製，請確認它正常運作後再試一次。")
            continue  # one it could not answer is left out before anything is sent
        bases[pid], stats[pid] = base, st
        rec[pid] = {"versions": {"orig": {"recipe": {}, "by": "原圖", "summary": "", "words": "不做任何調整"},
                                 "local": {"recipe": recipe, "by": "地端", "summary": str(d.get("summary", "")).strip()[:200],
                                           "words": retouch.describe(recipe)}}}  # fmt: skip
    ids = [pid for pid in ids if pid in rec]
    if len(ids) < 2:
        raise local_vlm.LocalModelError("地端模型沒有替足夠的照片提出後製，請確認它正常運作後再試一次。")

    # propose: every teacher, from the same untouched photos and the same measurements
    if not step("外部評審各自決定每張照片的後製"):
        return {"cancelled": True}
    parts: list = [
        f"下面有 {len(ids)} 張照片，請替每一張決定後製的方向，每張分開決定。id 是照片編號。\n"
        "每張照片前面附有程式量測的數據，只是參考：夜景或刻意的暗調不需要照數據修正。\n\n"
        f"{retouch.ADJUST_GUIDE}\n- summary：一句話說明這張為什麼這樣修；不需要後製就說明原因，並把所有項目給 0、裁切給 0、0、100、100\n\n"
        f"{FRAMING}"
    ]
    for pid in ids:
        parts += [f"下一張的量測：{retouch._measured(stats[pid])}", f"照片編號 {pid}：", Img(ctx.preview_bytes(pid, px_cloud))]
    got = seminar._ask_all(ctx, teachers, "retouch_propose",
                           lambda t: {"system": retouch.SUGGEST_SYSTEM, "parts": parts, "schema": PROPOSE_SCHEMA, "max_tokens": 6000 + 800 * len(ids)},
                           photos=len(ids))  # fmt: skip
    for t in seminar._live(teachers):
        for e in got[t["i"]].get("edits") or []:
            pid = e.get("id") if isinstance(e, dict) else None
            if pid in rec:
                recipe = retouch.intents_to_recipe(e, stats[pid])
                rec[pid]["versions"][f"t{t['i']}"] = {"recipe": recipe, "by": t["label"], "summary": str(e.get("summary", "")).strip()[:200],
                                                     "words": retouch.describe(recipe)}  # fmt: skip
        if not any(f"t{t['i']}" in rec[p]["versions"] for p in ids):
            t["error"] = "沒有提出任何後製"
    live = seminar._live(teachers)

    # the versions to judge: an edit that changes nothing is the untouched photo, and is not judged twice
    rng = random.Random(sum(ids) * 7919 + len(ids))
    no = 0
    for pid in ids:
        p = rec[pid]
        keys = ["orig"] + [k for k, v in p["versions"].items() if k != "orig" and not editing.is_identity(v["recipe"])]
        for k, v in p["versions"].items():
            v["unchanged"] = k != "orig" and k not in keys
        rng.shuffle(keys)
        p["numbers"] = {}
        for k in keys:
            no += 1
            p["numbers"][str(no)] = k
        p["scores"] = {k: {"by": {}, "local": None, "panel": None} for k in keys}
    pictures = {(pid, k): editing.render(bases[pid], rec[pid]["versions"][k]["recipe"]) if k != "orig" else bases[pid]
                for pid in ids for k in rec[pid]["scores"]}  # fmt: skip
    total = done + no + 4 + len(ids)

    # judge: the on-device model, one version at a time, not told which is which
    for pid in ids:
        for k in rec[pid]["numbers"].values():
            if not step("地端模型為每個版本打分數"):
                return {"cancelled": True}
            try:
                d = vlm.chat_json(seminar.CRITIC + seminar.guide(ctx, pid) + "\n只輸出 JSON。", "請評價這張照片：\n" + seminar.ASK,
                                  [imaging.jpeg_bytes(imaging.resized(pictures[pid, k], px_local), 88)], seminar._item(), max_tokens=700)  # fmt: skip
                rec[pid]["scores"][k]["local"] = seminar._clean(d)["scores"]
            except local_vlm.LocalModelError:
                pass  # its opinion of this version is simply missing

    # judge: the teachers, all versions of a photo side by side, in an order that gives nothing away
    if not step("外部評審盲評每個版本"):
        return {"cancelled": True}
    parts = [
        f"下面是 {len(ids)} 張照片各自的幾個版本，同一張照片的版本放在一起。有的版本做過後製，有的完全沒有動，順序是隨機的。"
        "請像評審一樣為每一個版本打分數，同一張照片的版本之間要比得出高下：後製讓照片變好就給比較高的分數，"
        "修過頭、顏色不自然就給比較低的分數。\n"
        "有些版本裁切過：裁掉了邊緣的路人或雜物、畫面因此更乾淨，是進步；"
        "裁掉了重要的東西、切到主體或讓畫面變得侷促，是退步。\n"
        "- no 是作品編號\n- composition / lighting / color / subject / story / overall：構圖、光線、色彩、主體明確度、意境與故事、整體印象，各 1～10 分\n"
        "- note：這個版本和同一張照片的其他版本相比，好在哪裡或差在哪裡，一句話"
    ]
    for j, pid in enumerate(ids):
        nums = list(rec[pid]["numbers"])
        parts.append(f"第 {j + 1} 張照片有 {len(nums)} 個版本：" + "、".join(f"作品 {x}" for x in nums))
        for x in nums:
            parts += [f"作品 {x}：", Img(imaging.jpeg_bytes(imaging.resized(pictures[pid, rec[pid]["numbers"][x]], EVAL_PX), 88))]
    where = {x: (pid, k) for pid in ids for x, k in rec[pid]["numbers"].items()}
    got = seminar._ask_all(ctx, teachers, "retouch_judge",
                           lambda t: {"system": seminar.CRITIC, "parts": parts, "schema": JUDGE_SCHEMA, "max_tokens": 6000 + 300 * no},
                           photos=len(ids))  # fmt: skip
    for t in seminar._live(teachers):
        seen = 0
        for r in got[t["i"]].get("reviews") or []:
            x = str(r.get("no")) if isinstance(r, dict) else ""
            if x in where:
                pid, k = where[x]
                rec[pid]["scores"][k]["by"][str(t["i"])] = _scores(r)
                seen += 1
        if seen < max(2, no // 2):
            t["error"] = "沒有評完這些版本"
    live = seminar._live(teachers)
    del pictures

    # what the scores say
    for pid in list(ids):
        p = rec[pid]
        for k, sc in p["scores"].items():
            sc["by"] = {i: v for i, v in sc["by"].items() if any(str(t["i"]) == i for t in live)}
            sc["panel"] = _mean(list(sc["by"].values()))
        if not p["scores"]["orig"]["panel"]:
            ids.remove(pid)  # nobody scored the untouched photo: there is nothing to compare its edits with
            continue
        for k, v in p["versions"].items():
            if v.get("unchanged"):
                p["scores"][k] = {**p["scores"]["orig"], "same_as": "orig"}
        scored = [k for k in p["versions"] if p["scores"].get(k, {}).get("panel")]
        o = p["scores"]["orig"]["panel"]["overall"]
        for k in scored:
            p["versions"][k]["gain"] = round(p["scores"][k]["panel"]["overall"] - o, 2)
        # the best version; with a tie, the one that changed the photo least
        p["best"] = max(scored, key=lambda k: (p["scores"][k]["panel"]["overall"], -retouch.distance(p["versions"][k]["recipe"], {})))
        mine = [k for k in scored if p["scores"][k].get("local")]
        p["local_best"] = max(mine, key=lambda k: (p["scores"][k]["local"]["overall"], -retouch.distance(p["versions"][k]["recipe"], {}))) if mine else None
    if len(ids) < 2:
        raise CloudError("外部評審沒有評完這些版本，請再試一次。")

    def gains(key: str) -> list[float]:
        return [rec[p]["versions"][key]["gain"] for p in ids if "gain" in rec[p]["versions"].get(key, {})]

    lg = gains("local")
    summary = {
        "local_gain": round(statistics.fmean(lg), 2) if lg else None,
        "local_better": sum(1 for g in lg if g > 0), "local_worse": sum(1 for g in lg if g < 0), "local_n": len(lg),
        "untouched_best": sum(1 for p in ids if rec[p]["best"] == "orig"),
        "local_best": sum(1 for p in ids if rec[p]["best"] == "local"),
        "judged_alike": sum(1 for p in ids if rec[p]["local_best"] == rec[p]["best"]),
        "judged_n": sum(1 for p in ids if rec[p]["local_best"]),
    }  # fmt: skip
    # how much cropping there was, and whether it paid: a session where nobody crops teaches nothing about cropping
    summary["crops"] = {
        "local": sum(1 for p in ids if "crop" in rec[p]["versions"]["local"]["recipe"]),
        "teachers": sum(1 for p in ids for k, v in rec[p]["versions"].items() if k.startswith("t") and "crop" in v["recipe"]),
        "best": sum(1 for p in ids if "crop" in rec[p]["versions"][rec[p]["best"]]["recipe"]),
    }
    for t in live:
        tg = gains(f"t{t['i']}")
        t["gain"] = round(statistics.fmean(tg), 2) if tg else None
        t["best"] = sum(1 for p in ids if rec[p]["best"] == f"t{t['i']}")

    # advice: the lead teacher is shown what the on-device model did and how everything scored
    if not step("寫給地端模型的後製建議"):
        return {"cancelled": True}
    advice = lead = None
    for t in list(live):
        me = f"t{t['i']}"
        lines = []
        for j, pid in enumerate(ids):
            p = rec[pid]
            row = [f"照片 {j + 1}　量測：{retouch._measured(stats[pid])}", f"  不後製：{p['scores']['orig']['panel']['overall']:.1f} 分"]
            for k, v in p["versions"].items():
                if k == "orig" or "gain" not in v:
                    continue
                who = "它的後製" if k == "local" else "你的後製" if k == me else "另一位評審的後製"
                row.append(f"  {who}：{v['words']}（{v['summary'] or '沒有說明'}）→ {p['scores'][k]['panel']['overall']:.1f} 分")
            row.append(f"  分數最高的是：{'不後製' if p['best'] == 'orig' else '它的後製' if p['best'] == 'local' else '你的後製' if p['best'] == me else '另一位評審的後製'}")
            lines.append("\n".join(row))
        ask = {"system": "你是資深修圖師，正在指導一位新進的修圖師。全部用繁體中文。", "schema": ADVICE_SCHEMA, "max_tokens": 12000, "parts": [
            f"你和一個在使用者電腦上執行的小型視覺模型，剛各自替同樣的 {len(ids)} 張照片決定了後製。"
            "所有版本連同沒有後製的原圖混在一起、不標示是誰修的，交給評審打分數。下面是每張照片的結果，分數是整體印象 1～10 分。\n"
            "它只能做整體調整（曝光、對比、亮部、暗部、色溫、飽和度、清晰度、暗角、黑白）、裁切和轉正，幅度由程式依量測決定，它決定的是方向。\n\n"
            + "\n\n".join(lines)
            + f"\n\n整體來說，它的後製平均讓分數 {summary['local_gain']:+.1f} 分，{summary['local_better']} 張變好、{summary['local_worse']} 張變差；"
            f"有 {summary['untouched_best']} 張是不後製最好。\n"
            f"裁切的情況：它在 {summary['crops']['local']} 張照片提出裁切，評審的版本裡有 {summary['crops']['teachers']} 個裁切過；"
            f"{len(ids)} 張照片裡，分數最高的版本有 {summary['crops']['best']} 個是裁切過的。\n\n"
            "請寫一份給它的後製建議，目的是讓它之後獨自修圖時，修出來的照片更常比原圖好：\n"
            "- summary：它目前的後製水準，一兩句話\n- did_well：它做得好、應該保持的 1～2 件事\n"
            "- habits：它反覆出現的 2～4 個毛病。pattern 是毛病，evidence 指出是哪幾張照片，correction 是該怎麼改。"
            "邊緣的雜物也看一下：如果有照片是別人把邊上的路人或雜物裁掉而分數比較高、它卻沒裁，或它裁了反而變差，可以列為一個毛病\n"
            + RULE_ASK
            + "\n裁切只是用來拿掉邊角多餘的東西，不是每張都要裁。這一場如果有版本靠裁掉邊緣的路人或雜物拿到比原圖高的分數，"
            "或它裁了反而變差，rules 裡可以有一條關於裁切的：畫面邊緣出現什麼才裁、裁哪一邊、什麼情況不該裁。沒有這樣的例子就不要寫。"]}  # fmt: skip
        a = seminar._ask_all(ctx, [t], "retouch_advice", lambda _t: ask).get(t["i"])
        if a is None:
            continue
        advice = {k: v for k, v in seminar.tidy_advice(a).items() if k != "copying"}
        if advice["rules"] or advice["habits"]:
            lead = t
            break
        t["error"], advice = "沒有寫出可用的建議", None
    if advice is None or lead is None:
        raise CloudError("外部模型沒有寫出可用的建議，請再試一次。")
    lead["lead"] = True
    live = [t for t in teachers if not t["error"]]

    # notebook: what it takes from the advice, added to its retouching notebook
    if not step("地端模型讀建議並把學到的寫進後製筆記"):
        return {"cancelled": True}
    old = before["rules"]
    reflection, add, revise, by = seminar.reflect(vlm, "修圖師", advice, old, notes="後製筆記", no_numbers="不要寫數值或幅度，只寫方向和條件")
    keep = ("i", "label", "name", "provider", "access", "model", "effort", "lead", "error", "tokens_in", "tokens_out", "seconds", "calls",
            "served", "gain", "best")  # fmt: skip
    tokens = sum(t["tokens_in"] + t["tokens_out"] for t in teachers)
    data = {
        "photos": {str(p): rec[p] for p in ids}, "teachers": [{k: t.get(k) for k in keep} for t in teachers],
        "local": {"model": vlm.model}, "summary": summary, "advice": advice, "reflection": reflection, "rules_before": old,
        "written_by": by, "knowledge_before": before["id"], "knowledge_after": None, "retest": None, "adopted": True, "applied": {},
    }  # fmt: skip
    cur = ctx.db.run(
        "INSERT INTO retouch_sessions(created_at, photo_ids, data, provider, model, local_model, tokens) VALUES (?,?,?,?,?,?,?)",
        (time.time(), json.dumps(ids), json.dumps(data, ensure_ascii=False), lead["provider"], lead.get("served") or lead["model"], vlm.model, tokens),
    )
    sid = cur.lastrowid
    rules, added, revised = notebook.amend(old, add, revise, sid)
    data["knowledge_after"] = notebook.save(ctx, rules, reflection, "seminar" if by == "local" else "teacher", sid, KIND)["id"]

    # retest: it edits the same photos again, with the new notebook. Did its edits move toward the ones that scored best?
    was, now = [], []
    for pid in ids:
        if not step("複習：地端模型帶著新的筆記重新決定後製"):
            break
        try:
            _, recipe, _ = retouch.propose_local(ctx, vlm, pid, bases[pid], stats[pid], rounds=1, note=FRAMING)
        except local_vlm.LocalModelError:
            continue
        p = data["photos"][str(pid)]
        p["retest"] = {"recipe": recipe, "words": retouch.describe(recipe),
                       "before": retouch.distance(p["versions"]["local"]["recipe"], _target(p)),
                       "after": retouch.distance(recipe, _target(p))}  # fmt: skip
        was.append(p["retest"]["before"])
        now.append(p["retest"]["after"])
    if len(now) == len(ids):  # with a photo missing the two figures would not compare like with like
        a, b = round(statistics.fmean(was), 3), round(statistics.fmean(now), 3)
        data["retest"] = {"before": a, "after": b, "verdict": "better" if b <= a - 0.02 else "worse" if b >= a + 0.02 else "same"}
        if data["retest"]["verdict"] == "worse":
            notebook.activate(ctx, before["id"], KIND)  # kept as a version, not put to use
            data["adopted"] = False
    data.update(rules_after=rules, added=added, revised=revised)
    ctx.db.run("UPDATE retouch_sessions SET data=? WHERE id=?", (json.dumps(data, ensure_ascii=False), sid))
    progress(total, total, "完成")
    return {"id": sid, "photos": len(ids), "tokens": tokens, "teachers": len(live), "dropped": len(teachers) - len(live),
            "local_gain": summary["local_gain"], "local_better": summary["local_better"], "local_worse": summary["local_worse"],
            "crops": summary["crops"], "rules": len(rules), "added": len(added), "revised": len(revised), "written_by": by,
            "verdict": (data["retest"] or {}).get("verdict"), "adopted": data["adopted"]}  # fmt: skip


# --------------------------------------------------------------------- state


def get(ctx: Ctx, sid: int) -> dict:
    r = ctx.db.one("SELECT * FROM retouch_sessions WHERE id=?", (sid,))
    if r is None:
        raise KeyError(sid)
    return {"id": r["id"], "created_at": r["created_at"], "photo_ids": json.loads(r["photo_ids"]), "provider": r["provider"], "model": r["model"],
            "local_model": r["local_model"], "tokens": r["tokens"], "dims": DIMS, **json.loads(r["data"])}  # fmt: skip


def adopt(ctx: Ctx, sid: int, pid: int, key: str) -> dict:
    """Makes one of a seminar's versions the photo's edit. The untouched version clears the edit. The original file is never changed."""
    s = get(ctx, sid)
    p = s["photos"].get(str(pid))
    if p is None or key not in p["versions"]:
        raise KeyError(key)
    retouch.save_recipe(ctx, pid, p["versions"][key]["recipe"])
    row = json.loads(ctx.db.val("SELECT data FROM retouch_sessions WHERE id=?", (sid,)))
    row.setdefault("applied", {})[str(pid)] = key
    ctx.db.run("UPDATE retouch_sessions SET data=? WHERE id=?", (json.dumps(row, ensure_ascii=False), sid))
    return get(ctx, sid)


def overview(ctx: Ctx) -> dict:
    sessions = []
    for r in ctx.db.all("SELECT id, created_at, photo_ids, data, local_model, tokens FROM retouch_sessions ORDER BY id"):
        d = json.loads(r["data"])
        sessions.append({"id": r["id"], "created_at": r["created_at"], "photos": len(json.loads(r["photo_ids"])),
                         "teachers": [{"name": t["name"], "gain": t.get("gain")} for t in d["teachers"] if not t["error"]],
                         "local_model": r["local_model"], "tokens": r["tokens"], "summary": d["summary"], "retest": d.get("retest"),
                         "adopted": d.get("adopted", True), "had_rules": len(d.get("rules_before") or [])})  # fmt: skip
    k = notebook.current(ctx, KIND)
    return {
        "knowledge": k, "versions": notebook.versions(ctx, KIND), "sessions": sessions,
        "picks": ctx.db.val("SELECT COUNT(*) FROM photos WHERE flag='pick' AND error IS NULL"),
        "in_prompt": [r["id"] for r in notebook.general(k["rules"])],
        "general_in_prompt": notebook.GENERAL_IN_PROMPT, "specific_in_prompt": notebook.SPECIFIC_IN_PROMPT,
        "rule_len": notebook.RULE_LEN, "max_photos": MAX_PHOTOS, "dims": DIMS,
    }
