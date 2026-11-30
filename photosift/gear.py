"""Settings lessons for the cameras and lenses the user actually shoots with.

The habits review says what to change. This says how to change it on the
user's own equipment: which mode, which function, where it is found on that
camera, and what value to start from.

The two halves are kept apart. What is true of the user's shooting is measured
here, from the files: which bodies and lenses, at what settings, with which
problems coming back. That goes to a model as text; no photo is sent. The
model's part is knowing the equipment.

Models misremember menus. So every item carries how sure the model is of the
name and the place, an unsure one is shown as unsure, and the page offers a way
to look each function up in the manual. Nothing here is presented as fact about
a menu path the model was not sure of.
"""

from __future__ import annotations

import json
import time
from collections import Counter

from . import contest, ingest, local_vlm, mentor, shooting, taxonomy
from .cloud import CloudError, get_provider
from .context import Ctx

MIN_PHOTOS = 5        # a body seen on fewer photos than this says nothing about how it is used
MAX_AT_ONCE = 3       # bodies written for in one go
LENSES_PER_BODY = 4
EST_TOKENS = 5500     # per body: the brief, the lesson, and some thinking
SURE = ("high", "medium", "low")


def _share(n: int, of: int) -> float:
    return round(n / of, 3) if of else 0.0


def _top(values, k: int = 3) -> list[dict]:
    c = Counter(v for v in values if v)
    total = sum(c.values())
    return [{"name": name, "n": n, "share": _share(n, total)} for name, n in c.most_common(k)]


def inventory(ctx: Ctx) -> dict:
    """The bodies and lenses in the library, and how each has been used. Measured, with no model involved."""
    rows = mentor.enrich(ctx, mentor.load(ctx, "p.is_best=1"))
    book = mentor.lens_book(ctx)
    by: dict[str, list[dict]] = {}
    for p in rows:
        if p.get("camera"):
            by.setdefault(p["camera"], []).append(p)
    cameras = []
    for name, ps in sorted(by.items(), key=lambda kv: -len(kv[1])):
        if len(ps) < MIN_PHOTOS:
            continue
        n = len(ps)
        set_ = [p for p in ps if p.get("aperture") and p.get("shutter_s") and p.get("iso")]
        issues: Counter = Counter()
        for p in ps:
            for f in p["_d"]["findings"]:
                if f["level"] in ("fix", "tip"):
                    issues[f["key"]] += 1
        days = sorted(p["taken_at"][:10] for p in ps if p.get("time_source") == "exif")
        lenses = []
        for lens, n_lens in Counter(p["lens"] for p in ps if p.get("lens")).most_common(LENSES_PER_BODY):
            lp = [p for p in ps if p.get("lens") == lens]
            focal = sorted(p["focal"] for p in lp if p.get("focal"))
            aps = [p["aperture"] for p in lp if p.get("aperture")]
            widest = min((a for _, a in book.get((name, lens), [])), default=None)
            lenses.append({
                "name": lens, "n": n_lens, "share": _share(n_lens, n),
                "focal": [round(focal[0]), round(focal[-1])] if focal else None,
                "widest": widest,
                "wide_open": _share(sum(1 for p in lp if widest and p.get("aperture") and p["aperture"] <= widest * 1.12), len(aps)),
                "stopped_down": _share(sum(a >= 11 for a in aps), len(aps)),
                "blurry": _share(sum(p["_blurry"] for p in lp), len(lp)),
                "safe_shutter": shooting.fmt_shutter(shooting.safe_shutter(max((p.get("focal35") or p.get("focal") or 0) for p in lp) or None)),
            })  # fmt: skip
        cameras.append({
            "name": name, "n": n, "share": _share(n, len(rows)), "phone": shooting.is_phone(name),
            "span": [days[0], days[-1]] if days else None,
            "program": _top(shooting.PROGRAM_ZH.get(p.get("exp_program") or "") for p in ps),
            "categories": _top(taxonomy.LABELS.get(p.get("category") or "") for p in ps),
            "aperture": mentor._dist(set_, lambda p: p["aperture"], mentor.APERTURE),
            "iso": mentor._dist(set_, lambda p: p["iso"], mentor.ISO),
            "focal": mentor._dist(ps, lambda p: p.get("focal35") or p.get("focal"), mentor.FOCAL),
            "blurry": _share(sum(p["_blurry"] for p in ps), n),
            "below_safe": _share(sum(1 for p in ps if p["_slow"] is not None and p["_slow"] > 0.5), sum(p["_slow"] is not None for p in ps)),
            "bias": _share(sum(1 for p in ps if abs(p.get("exp_bias") or 0) >= 0.3), n),
            "problems": [{"key": k, "title": mentor.KEY_ZH.get(k, k), "n": c, "share": _share(c, n)} for k, c in issues.most_common(5)],
            "lenses": lenses,
        })  # fmt: skip
    return {"photos": len(rows), "cameras": cameras}


def _dist_text(items: list[dict]) -> str:
    return "、".join(f"{x['name']} {x['share']:.0%}" for x in items) or "（沒有紀錄）"


def brief(cam: dict, notes: str = "") -> str:
    """What the program knows about one body and its lenses, as the model is told it."""
    span = f"{cam['span'][0][:7]} 到 {cam['span'][1][:7]}" if cam["span"] else "時間不明"
    lines = [
        f"機身：{cam['name']}（{'手機' if cam['phone'] else '相機'}）　{cam['n']} 張，佔他全部照片的 {cam['share']:.0%}，拍攝於 {span}",
        f"曝光模式：{_dist_text(cam['program'])}",
        f"最常拍的題材：{_dist_text(cam['categories'])}",
        f"焦段（等效）：{_dist_text(cam['focal'])}",
        f"光圈：{_dist_text(cam['aperture'])}",
        f"ISO：{_dist_text(cam['iso'])}",
        f"模糊的照片 {cam['blurry']:.0%}；快門低於安全快門的 {cam['below_safe']:.0%}；用了曝光補償的 {cam['bias']:.0%}",
        "程式診斷出反覆出現的問題：" + ("、".join(f"{x['title']}（{x['n']} 張，{x['share']:.0%}）" for x in cam["problems"]) or "沒有明顯的問題"),
    ]
    for lens in cam["lenses"]:
        if cam["phone"]:  # a phone's "lenses" are its camera modules: there is no aperture ring to speak of
            lines.append(f"鏡頭模組：{lens['name']}　{lens['n']} 張")
            continue
        focal = f"{lens['focal'][0]}–{lens['focal'][1]}mm" if lens["focal"] and lens["focal"][0] != lens["focal"][1] else (f"{lens['focal'][0]}mm" if lens["focal"] else "焦段不明")
        lines.append(
            f"鏡頭：{lens['name']}　{lens['n']} 張，用過的焦段 {focal}"
            + (f"，見過最大的光圈 f/{lens['widest']:g}，其中 {lens['wide_open']:.0%} 是開到最大拍的" if lens["widest"] else "")
            + f"，{lens['stopped_down']:.0%} 縮到 f/11 以上，模糊的 {lens['blurry']:.0%}，在最長焦段手持的安全快門約 {lens['safe_shutter']}"
        )
    if notes:
        lines.append(f"學生自己的補充：{notes}")
    return "\n".join(lines)


_T = {"type": "string"}
_SURE = {"type": "string", "enum": list(SURE)}
GUIDE_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": _T,
        "base": {"type": "array", "items": {
            "type": "object", "properties": {"setting": _T, "value": _T, "where": _T, "why": _T, "sure": _SURE},
            "required": ["setting", "value", "where", "why", "sure"], "additionalProperties": False}},
        "fixes": {"type": "array", "items": {
            "type": "object", "properties": {"problem": _T, "steps": {"type": "array", "items": _T}},
            "required": ["problem", "steps"], "additionalProperties": False}},
        "recipes": {"type": "array", "items": {
            "type": "object", "properties": {"scene": _T, "mode": _T, "settings": _T, "note": _T},
            "required": ["scene", "mode", "settings", "note"], "additionalProperties": False}},
        "memory": _T,
        "lenses": {"type": "array", "items": {
            "type": "object", "properties": {"lens": _T, "best": _T, "tips": {"type": "array", "items": _T}, "sure": _SURE},
            "required": ["lens", "best", "tips", "sure"], "additionalProperties": False}},
        "caveats": _T,
    },
    "required": ["summary", "base", "fixes", "recipes", "memory", "lenses", "caveats"],
    "additionalProperties": False,
}  # fmt: skip

GUIDE_SYSTEM = (
    "你是熟悉各廠牌相機操作的攝影老師，正在教一位學生把他自己的器材設定好。"
    "你會拿到程式從他的照片量出來的事實：他用哪一台機身和哪些鏡頭、平常怎麼設定、哪些問題反覆出現。\n"
    "- 針對他的機型寫：功能要用這台相機上的名稱（繁體中文介面的寫法，後面括號附英文原名），並說明在相機上哪裡設定"
    "（哪個按鈕、轉盤，或選單的哪個分類）。\n"
    "- 誠實：你對這個機型某個功能的名稱或位置沒有把握時，sure 寫 low，where 只說它屬於哪一類設定，"
    "不要編造選單路徑、分頁編號或頁碼。這台相機沒有的功能不要寫。機身是手機時，只寫它內建相機 App 做得到的事。\n"
    "- 有根據：每一項建議都要對應到他的數據（哪個比例、哪個問題），不寫放諸四海皆準的清單。"
    "快門、光圈、ISO 的建議值從程式給的數字出發。\n"
    "- 聚焦：先講最該改的。學生一次改不了十件事。\n"
    "全部用繁體中文。"
)

ASK = (
    "\n\n請為這台機身寫一份設定教學：\n"
    "- summary：一句話，他目前怎麼用這台，最該改的是什麼\n"
    "- base：5～8 項基本設定，讓這台相機適合他平常拍的東西，依重要性排列。setting 是功能名稱；value 是建議設成什麼；"
    "where 是在相機上哪裡設定；why 用他的數據說明為什麼；sure 是你對名稱和位置的把握（high／medium／low）\n"
    "- fixes：針對程式診斷出的問題，最多 3 個。problem 寫是哪個問題；steps 是在這台相機上一步一步怎麼做（2～4 步）。沒有明顯的問題就給空陣列\n"
    "- recipes：他最常拍的 2～3 種題材，各一組起手設定。scene 是題材；mode 是曝光模式；"
    "settings 是光圈、快門、ISO、對焦和測光各怎麼設；note 是什麼情況下要改\n"
    "- memory：這台如果能把一組設定存成自訂模式，說明怎麼把上面的設定存進去；沒有這個功能就留空字串\n"
    "- lenses：上面列出的每一支鏡頭（手機是每個鏡頭模組）各一筆，lens 欄位照抄名稱。best 是這支鏡頭畫質最好的光圈範圍，"
    "以及縮到多小會因繞射變軟（手機寫這個鏡頭模組適合拍什麼）；tips 是 1～3 條針對他用法的建議；sure 是你對這支鏡頭特性的把握\n"
    "- caveats：一兩句話，提醒哪些地方要以相機實際的畫面或說明書為準"
)


def _s(v, n: int = 300) -> str:
    return " ".join(str(v or "").split())[:n]


def _sure(v) -> str:
    return v if v in SURE else "low"  # no answer about how sure it is counts as not sure


def clean(d: dict, cam: dict) -> dict:
    """A lesson as it is stored and shown: bounded, and with nothing about a lens the body was not used with."""
    known = {x["name"] for x in cam["lenses"]}
    return {
        "summary": _s(d.get("summary"), 240),
        "base": [{"setting": _s(x.get("setting"), 80), "value": _s(x.get("value"), 120), "where": _s(x.get("where"), 200), "why": _s(x.get("why")),
                  "sure": _sure(x.get("sure"))} for x in (d.get("base") or [])[:8] if isinstance(x, dict) and _s(x.get("setting"))],
        "fixes": [{"problem": _s(x.get("problem"), 100), "steps": [_s(t, 240) for t in (x.get("steps") or [])[:5] if _s(t)]}
                  for x in (d.get("fixes") or [])[:3] if isinstance(x, dict) and _s(x.get("problem"))],
        "recipes": [{"scene": _s(x.get("scene"), 60), "mode": _s(x.get("mode"), 60), "settings": _s(x.get("settings")), "note": _s(x.get("note"), 240)}
                    for x in (d.get("recipes") or [])[:3] if isinstance(x, dict) and _s(x.get("scene"))],
        "memory": _s(d.get("memory"), 400),
        "lenses": [{"lens": x["lens"], "best": _s(x.get("best"), 240), "tips": [_s(t, 240) for t in (x.get("tips") or [])[:3] if _s(t)],
                    "sure": _sure(x.get("sure"))} for x in (d.get("lenses") or []) if isinstance(x, dict) and x.get("lens") in known],
        "caveats": _s(d.get("caveats"), 300),
    }  # fmt: skip


def _pick(inv: dict, cameras: list[str] | None) -> list[dict]:
    by = {c["name"]: c for c in inv["cameras"]}
    chosen = [by[n] for n in (cameras or []) if n in by] if cameras else inv["cameras"][:2]
    return chosen[:MAX_AT_ONCE]


def outgoing(ctx: Ctx, cameras: list[str] | None = None, notes: str = "") -> dict:
    """What writing the lessons would send out, for the user to see first: text only, the measurements below."""
    chosen = _pick(inventory(ctx), cameras)
    prov = ctx.settings.cloud.provider
    return {"cameras": [c["name"] for c in chosen], "briefs": [brief(c, _s(notes, 300)) for c in chosen], "provider": prov,
            "model": ctx.settings.cloud.models.get(prov, ""), "est_tokens": EST_TOKENS * len(chosen)}  # fmt: skip


def write(ctx: Ctx, cameras: list[str] | None = None, notes: str = "", mode: str = "cloud",
          progress=lambda done, total, msg: None, cancelled=lambda: False) -> dict:  # fmt: skip
    """A settings lesson for each chosen body, one request each. Text only. mode: cloud | local."""
    ingest.refresh_meta(ctx, progress)
    chosen = _pick(inventory(ctx), cameras)
    if not chosen:
        raise ValueError(f"相片庫裡沒有拍攝資訊足夠的機身（至少要有 {MIN_PHOTOS} 張帶有相機型號的照片）。")
    notes = _s(notes, 300)
    prov = get_provider(ctx.settings) if mode == "cloud" else None
    vlm = local_vlm.LocalVLM(ctx.settings.local, role="judge") if mode != "cloud" else None
    tokens, written, failed = 0, [], []
    for i, cam in enumerate(chosen):
        if cancelled():
            break
        progress(i, len(chosen), f"寫 {cam['name']} 的設定教學")
        user = "下面是程式從學生的照片量出來的事實。\n\n" + brief(cam, notes) + ASK
        try:
            if prov is not None:
                res = prov.generate(system=GUIDE_SYSTEM, parts=[user], schema=GUIDE_SCHEMA, max_tokens=9000)
                contest.log_call(ctx, res, prov.name, "gear_guide", None)
                data, model, by = res.data, res.model, prov.name
                tokens += res.input_tokens + res.output_tokens
            else:
                data, model, by = vlm.chat_json(GUIDE_SYSTEM + "\n只輸出 JSON。", user, None, GUIDE_SCHEMA, max_tokens=3000), vlm.model, "local"
        except (CloudError, local_vlm.LocalModelError) as e:
            if not written and cam is chosen[-1]:
                raise  # nothing was written for any body: say why
            failed.append({"camera": cam["name"], "error": str(e)})
            continue
        guide = clean(data, cam)
        if not guide["base"] and not guide["recipes"]:
            failed.append({"camera": cam["name"], "error": "模型沒有寫出可用的教學"})
            continue
        ctx.db.run(
            "INSERT INTO gear_guides(camera, data, facts, notes, provider, model, created_at) VALUES (?,?,?,?,?,?,?) "
            "ON CONFLICT(camera) DO UPDATE SET data=excluded.data, facts=excluded.facts, notes=excluded.notes, provider=excluded.provider, "
            "model=excluded.model, created_at=excluded.created_at",
            (cam["name"], json.dumps(guide, ensure_ascii=False), json.dumps(cam, ensure_ascii=False), notes, by, model, time.time()),
        )
        written.append(cam["name"])
    if not written and failed:
        raise CloudError(failed[0]["error"])
    progress(len(chosen), len(chosen), "完成")
    return {"written": written, "failed": failed, "tokens": tokens, "mode": mode}


def guides(ctx: Ctx) -> dict[str, dict]:
    out = {}
    for r in ctx.db.all("SELECT * FROM gear_guides ORDER BY created_at DESC"):
        out[r["camera"]] = {"camera": r["camera"], "guide": json.loads(r["data"]), "facts": json.loads(r["facts"]) if r["facts"] else None,
                            "notes": r["notes"] or "", "provider": r["provider"], "model": r["model"], "created_at": r["created_at"]}  # fmt: skip
    return out


def state(ctx: Ctx) -> dict:
    """Everything the page shows: what is owned and how it is used, and the lessons written so far."""
    inv = inventory(ctx)
    return {**inv, "guides": guides(ctx), "max_at_once": MAX_AT_ONCE, "min_photos": MIN_PHOTOS, "est_tokens": EST_TOKENS}
