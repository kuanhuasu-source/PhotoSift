"""Contest selection: where the on-device model and the external model work together.

    coach      external model writes the rubric for this contest      (text only)
    local      on-device model scores every candidate with it         (zero tokens)
    calibrate  external model scores a small sample; the local scores
               are then mapped onto its scale and it tells the local
               judge what it keeps getting wrong                      (a handful of images)
    finals     external model critiques and ranks only the finalists  (a few dozen images)

Each step is resumable and every external call is logged with its token cost.
"""

from __future__ import annotations

import hashlib
import json
import math
import time
from datetime import date, timedelta
from typing import Callable

import numpy as np

from . import local_vlm, taxonomy
from .cloud import CloudError, CloudResult, Img, estimate_image_tokens, get_provider
from .context import Ctx
from .shooting import PHONE_MAKERS

Progress = Callable[[int, int, str], None]
Cancelled = Callable[[], bool]

DEFAULT_SIZES = {"pool": 150, "calibration": 16, "triage": 48, "finals": 12, "picks": 5}
TEACHER_BATCH = 8
FINAL_BATCH = 6
JURY_SIZE = 8
SHEET_TILES = 16

# Used when no external model is configured, so the app still works fully offline.
DEFAULT_RUBRIC = {
    "criteria": [
        {"key": "c1", "name": "主題契合", "weight": 25, "description": "照片內容與比賽主題的關聯是否一看就懂。",
         "high": "主題明確，不需要說明就能看出與比賽主題的關係。", "low": "看不出與主題有關，或關聯很牽強。"},
        {"key": "c2", "name": "意境與故事", "weight": 25, "description": "畫面是否傳達情緒、氛圍或讓人想像背後的故事。",
         "high": "有明確的情緒或瞬間，讓人想多看幾秒。", "low": "只是記錄，沒有情緒或想像空間。"},
        {"key": "c3", "name": "構圖", "weight": 20, "description": "主體位置、線條、留白與畫面平衡。",
         "high": "主體突出，畫面乾淨，視線有引導。", "low": "主體不明、雜亂、地平線歪斜或裁切不當。"},
        {"key": "c4", "name": "光線與色彩", "weight": 15, "description": "光線的方向與質感，色彩是否協調。",
         "high": "光線有層次，色彩協調或有特色。", "low": "光線平淡、過曝或死黑，色彩混亂。"},
        {"key": "c5", "name": "技術品質", "weight": 15, "description": "對焦、清晰度、曝光與雜訊。",
         "high": "主體清晰，曝光準確。", "low": "模糊、晃動或嚴重曝光錯誤。"},
    ],
    "judge_brief": "你是攝影比賽的初審評審。先看照片是否符合主題，再看有沒有情緒與故事，最後看構圖、光線和清晰度。"
                   "一般的生活照給 4～5 分，只有明顯出色的才給 8 分以上。",
    "pitfalls": ["主體不明確", "地平線歪斜", "畫面雜亂", "主題不符"],
    "ideal": "一眼就能看出主題，並且有讓人停下來多看的情緒或瞬間。",
    "source": "builtin",
}  # fmt: skip


# --------------------------------------------------------------- who judges
#
# Each step that needs a judgement can be done by a different judge:
#
#     rubric     cloud: the external model writes it | local: the on-device model writes it | builtin: the general one
#     calibrate  cloud: one external model | panel: every teacher set for seminars | skip: none
#     finals     cloud | panel | local: the on-device model critiques each finalist, alone
#
# The first pass over every candidate is always the on-device model's: it is the only one that can look at
# hundreds of photos for nothing.

ENGINES = {"rubric": ("cloud", "local", "builtin"), "calibrate": ("cloud", "panel", "skip"), "finals": ("cloud", "panel", "local")}
ENGINE_DEFAULT = {"rubric": "cloud", "calibrate": "cloud", "finals": "cloud"}


def engines(c: dict) -> dict:
    got = {**ENGINE_DEFAULT, **(c["brief"].get("engines") or {})}
    return {k: (v if v in ENGINES[k] else ENGINE_DEFAULT[k]) for k, v in got.items() if k in ENGINES}


def set_engines(ctx: Ctx, cid: int, patch: dict) -> dict:
    c = get(ctx, cid)
    for k, v in patch.items():
        if k not in ENGINES or v not in ENGINES[k]:
            raise ValueError(f"{k}: {v}")
    b = {**c["brief"], "engines": {**engines(c), **patch}}
    _save(ctx, cid, brief=b)
    return b["engines"]


class LocalJudge:
    """The on-device model, answering the same call the external models answer. Costs nothing; one photo at a time."""

    provider = "local"

    def __init__(self, ctx: Ctx):
        self.vlm = local_vlm.LocalVLM(ctx.settings.local, role="judge")
        self.name = f"地端 {self.vlm.model}"

    def generate(self, *, system: str, parts: list, schema: dict, max_tokens: int = 1500) -> CloudResult:
        text = "\n".join(p for p in parts if isinstance(p, str))
        imgs = [p.data for p in parts if isinstance(p, Img)]
        t0 = time.time()
        d = self.vlm.chat_json(system + "\n只輸出 JSON。", text, imgs, schema, max_tokens=min(max_tokens, 3000))
        return CloudResult(data=d, input_tokens=0, output_tokens=0, model=self.vlm.model, seconds=round(time.time() - t0, 1), images=len(imgs))


def _member(i: int, name: str, provider: str, prov) -> dict:
    return {"i": i, "name": name, "provider": provider, "prov": prov, "error": None, "tokens_in": 0, "tokens_out": 0, "seconds": 0.0,
            "calls": 0, "fails": 0}  # fmt: skip


class Jury:
    """Whoever does a step: one external model, the panel, or the on-device model. Every member is asked the same."""

    def __init__(self, ctx: Ctx, engine: str, cid: int):
        self.ctx, self.engine, self.cid = ctx, engine, cid
        if engine == "local":
            j = LocalJudge(ctx)
            self.members = [_member(0, j.name, "local", j)]
        elif engine == "panel":
            from . import cloud, seminar

            ms = seminar._panel(ctx)
            for m in ms:
                m["fails"] = 0
                try:
                    m["prov"] = cloud.build(ctx.settings, m)
                except Exception as e:  # no key, no tool: the others carry on
                    m["error"] = str(e)[:300]
            seminar._live(ms)  # raises when not one of them can be reached
            self.members = ms
        else:
            prov = get_provider(ctx.settings)
            self.members = [_member(0, prov.name, prov.name, prov)]

    @property
    def local(self) -> bool:
        return self.engine == "local"

    @property
    def name(self) -> str:
        return "、".join(m["name"] for m in self.members if not m["error"])

    @property
    def px(self) -> int:
        return self.ctx.settings.local.image_px if self.local else self.ctx.settings.cloud.image_px

    def batch(self, n: int) -> int:
        return 1 if self.local else n

    def ask(self, purpose: str, system: str, parts: list, schema: dict, max_tokens: int | None = None, photos: int | None = None,
            lead_only: bool = False) -> list[tuple[dict, dict, str]]:  # fmt: skip
        """[(member, answer, model)], the lead first. A member that fails leaves; when none is left, CloudError."""
        live = [m for m in self.members if not m["error"]][: 1 if lead_only else None]
        kw = {"system": system, "parts": parts, "schema": schema, **({"max_tokens": max_tokens} if max_tokens else {})}
        if self.local:
            m = live[0]
            try:
                res = m["prov"].generate(**kw)
            except local_vlm.LocalModelError:
                m["fails"] += 1
                if m["fails"] >= 5 and not m["calls"]:
                    raise  # nothing works: say why rather than grind on
                return []
            m["calls"] += 1
            m["seconds"] = round(m["seconds"] + res.seconds, 1)
            return [(m, res.data, res.model)]
        from . import seminar

        got = seminar._ask_all(self.ctx, live, purpose, lambda t: kw, photos=photos, cid=self.cid)
        if not got:
            raise CloudError("；".join(f"{m['name']}：{m['error']}" for m in live if m["error"]) or "外部模型沒有回應。")
        return [(m, got[m["i"]], m.get("served") or m.get("model") or m["provider"]) for m in live if m["i"] in got]

    def used(self) -> list[dict]:
        return [{k: m[k] for k in ("name", "error", "tokens_in", "tokens_out", "calls")} for m in self.members]


# ------------------------------------------------------------------ contests


def create(ctx: Ctx, name: str, theme: str, rules: str = "", notes: str = "", scope: dict | None = None,
           sizes: dict | None = None, exclude_flawed: bool = True, max_per_event: int = 0, extra: dict | None = None) -> int:  # fmt: skip
    """`extra` carries what the definition wizard learned: constraints, profile, qa, examples, insight."""
    brief = {
        "theme": theme.strip(),
        "rules": rules.strip(),
        "notes": notes.strip(),
        "scope": scope or {},
        "sizes": {**DEFAULT_SIZES, **(sizes or {})},
        "exclude_flawed": exclude_flawed,
        "max_per_event": max_per_event,
        **{k: v for k, v in (extra or {}).items() if k in BRIEF_EXTRA and v},
    }
    cur = ctx.db.run(
        "INSERT INTO contests(name, created_at, brief) VALUES (?,?,?)",
        (name.strip() or "未命名比賽", time.time(), json.dumps(brief, ensure_ascii=False)),
    )
    return cur.lastrowid


BRIEF_EXTRA = ("constraints", "profile", "qa", "examples", "insight", "spec")  # spec: what a preliminary file must be


def get(ctx: Ctx, cid: int) -> dict:
    r = ctx.db.one("SELECT * FROM contests WHERE id=?", (cid,))
    if r is None:
        raise KeyError(cid)
    d = dict(r)
    for k in ("brief", "rubric", "calibration", "summary"):
        d[k] = json.loads(d[k]) if d[k] else None
    d["brief"]["sizes"] = {**DEFAULT_SIZES, **d["brief"].get("sizes", {})}  # contests made before a size existed
    return d


def _save(ctx: Ctx, cid: int, **cols) -> None:
    sets = ", ".join(f"{k}=?" for k in cols)
    vals = [json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v for v in cols.values()]
    ctx.db.run(f"UPDATE contests SET {sets} WHERE id=?", (*vals, cid))


def scope_sql(brief: dict) -> tuple[str, list]:
    """Which photos may enter at all: the chosen albums plus the contest's hard rules.

    Rules such as "taken this year" or "landscape orientation" are checked here from
    EXIF, at no cost, before any model looks at anything.
    """
    scope = brief.get("scope", brief) or {}
    cons = brief.get("constraints") or {}
    where, params = ["p.error IS NULL"], []
    for key, col in (("folders", "p.folder_id"), ("events", "p.event_id"), ("categories", "p.category")):
        vals = scope.get(key) or []
        if vals:
            where.append(f"{col} IN ({','.join('?' * len(vals))})")
            params += list(vals)
    if scope.get("min_rating"):
        where.append("p.rating >= ?")
        params.append(int(scope["min_rating"]))
    if cons.get("date_from") or cons.get("date_to"):
        where.append("p.time_source='exif'")  # a date rule cannot be checked without a real capture time
        if cons.get("date_from"):
            where.append("p.taken_at >= ?")
            params.append(str(cons["date_from"])[:10])
        if cons.get("date_to"):
            where.append("p.taken_at < ?")
            params.append((date.fromisoformat(str(cons["date_to"])[:10]) + timedelta(days=1)).isoformat())
    if cons.get("min_long_edge"):
        where.append("MAX(p.width, p.height) >= ?")
        params.append(int(cons["min_long_edge"]))
    shape = {"landscape": "p.width > p.height * 1.05", "portrait": "p.height > p.width * 1.05",
             "square": "ABS(p.width - p.height) <= 0.05 * p.width"}.get(cons.get("orientation"))  # fmt: skip
    if shape:
        where.append(shape)
    if cons.get("device") in ("phone", "camera"):
        phone = "(" + " OR ".join("LOWER(p.camera) LIKE ?" for _ in PHONE_MAKERS) + ")"
        where.append(phone if cons["device"] == "phone" else f"(p.camera IS NOT NULL AND NOT {phone})")
        params += [f"%{m}%" for m in PHONE_MAKERS]
    if cons.get("people") == "none":
        # Known to show nobody. Photos the local model has not described yet are kept and checked later.
        where.append("COALESCE(json_extract(p.vlm, '$.people'), 0) = 0")
    return " AND ".join(where), params


def scope_count(ctx: Ctx, brief: dict) -> int:
    w, p = scope_sql(brief)
    return ctx.db.val(f"SELECT COUNT(*) FROM photos p WHERE {w}", p) or 0


# ------------------------------------------------- recall: who gets a local look


def _probe_vectors(ctx: Ctx, texts: list[str]):
    """Text probes as vectors, cached for the life of the process."""
    if not texts:
        return None
    emb, _, _ = ctx.vectors()
    cache = ctx.__dict__.setdefault("_probe_cache", {})
    key = (emb.name, tuple(texts))
    if key not in cache:
        cache[key] = emb.texts(texts)
    return cache[key]


def _probe_text(p) -> str:
    return (p.get("en") or p.get("zh") or "").strip() if isinstance(p, dict) else str(p).strip()


def theme_scores(ctx: Ctx, rubric: dict, vecs: np.ndarray) -> tuple[np.ndarray, np.ndarray, list[str]] | None:
    """How well each photo matches any of the rubric's picture descriptions.

    Returns (score 0-100, index of the best probe, per-probe match matrix). The probes are
    different readings of the theme, so a photo only has to fit one of them well.
    """
    probes = [p for p in (rubric.get("probes") or []) if _probe_text(p)]
    if not probes or not len(vecs):
        return None
    emb, _, _ = ctx.vectors()
    pos = vecs @ _probe_vectors(ctx, [_probe_text(p) for p in probes]).T
    prob = emb.match_prob(pos)
    if prob is not None:
        best = prob.max(axis=1)
        score = np.clip((np.log10(np.maximum(best, 1e-12)) + 4.5) / 3.5, 0.0, 1.0) * 100.0
        avoid = [p for p in (rubric.get("avoid") or []) if _probe_text(p)]
        if avoid:
            bad = emb.match_prob(vecs @ _probe_vectors(ctx, [_probe_text(p) for p in avoid]).T).max(axis=1)
            score = np.where(bad > best * 3.0, score * 0.6, score)  # reads more like what the rubric warns against
        strength = prob
    else:  # an embedding model without calibrated probabilities: rank instead
        best = pos.max(axis=1)
        score = taxonomy.to_percentile(best)
        strength = pos
    return score.astype(np.float32), strength, [p.get("zh") or _probe_text(p) if isinstance(p, dict) else str(p) for p in probes]


def rank_candidates(ctx: Ctx, c: dict) -> list[dict]:
    """Every eligible photo, best bet first, with the reasons it is there.

    Four signals, all free: how well it fits a reading of the theme, the generic
    quality pre-score, the user's own taste, and this contest's liked/disliked examples.
    """
    from . import taste

    b = c["brief"]
    rubric = c.get("rubric") or {}
    ex = b.get("examples") or {}
    liked, disliked = set(ex.get("liked") or []), set(ex.get("disliked") or [])
    taste.update_library(ctx)
    w, p = scope_sql(b)
    w += " AND p.is_best=1 AND COALESCE(p.flag,'') != 'reject' AND p.prefilter IS NOT NULL"
    rows = ctx.db.all(f"SELECT p.id, p.flag, p.flags, p.prefilter, p.vlm_score, p.taste FROM photos p WHERE {w}", p)
    cand = []
    for r in rows:
        pinned = r["flag"] == "pick" or r["id"] in liked
        if r["id"] in disliked and r["flag"] != "pick":
            continue  # the user already said this one does not fit
        if b.get("exclude_flawed", True) and not pinned and json.loads(r["flags"] or "[]"):
            continue
        base = r["prefilter"] if r["vlm_score"] is None else 0.5 * r["prefilter"] + 0.5 * r["vlm_score"]
        cand.append({"id": r["id"], "pinned": pinned, "base": float(base), "taste": r["taste"], "theme": None,
                     "probe": None, "pref": None, "quota": False})  # fmt: skip
    if not cand:
        return []

    if ctx.db.val("SELECT COUNT(*) FROM embeddings"):
        _, ids, vecs = ctx.vectors()
        where = {int(pid): i for i, pid in enumerate(ids)}
        have = [d for d in cand if d["id"] in where]
        sub = vecs[[where[d["id"]] for d in have]] if have else vecs[:0]
        ts = theme_scores(ctx, rubric, sub)
        if ts is not None:
            score, strength, names = ts
            for d, sc, row in zip(have, score, strength):
                j = int(row.argmax())
                d["theme"], d["probe"] = round(float(sc), 1), names[j]
            # Each reading of the theme gets a few seats, so one popular reading cannot fill the pool.
            seats = max(2, int(b["sizes"]["pool"]) // (3 * len(names)))
            floor = 1e-4 if ctx.vectors()[0].match_prob(np.zeros(1)) is not None else -1.0
            for j in range(len(names)):
                for k in np.argsort(-strength[:, j])[:seats]:
                    if strength[k, j] >= floor:
                        have[int(k)]["quota"] = True
        pos = vecs[[where[i] for i in liked if i in where]]
        neg = vecs[[where[i] for i in disliked if i in where]]
        proto = taste.prototype_score(pos, neg, sub) if len(pos) else None
        if proto is not None:
            for d, v in zip(have, taste.to_percentile(proto)):
                d["pref"] = round(float(v), 1)

    weights = {"theme": 0.40, "base": 0.30, "taste": 0.15, "pref": 0.15}
    for d in cand:
        parts = [(d[k], wt) for k, wt in weights.items() if d[k] is not None]
        d["score"] = round(sum(v * wt for v, wt in parts) / sum(wt for _, wt in parts), 1)
    cand.sort(key=lambda d: (d["pinned"], d["quota"], d["score"], d["id"]), reverse=True)
    return cand


def candidate_pool(ctx: Ctx, c: dict) -> list[int]:
    """The photos the on-device judge will score: pinned ones, each theme reading's best, then the rest by score."""
    return [d["id"] for d in rank_candidates(ctx, c)[: int(c["brief"]["sizes"]["pool"])]]


def log_call(ctx: Ctx, res: CloudResult, provider: str, purpose: str, cid: int | None, photos: int | None = None) -> None:
    """`photos` is how many photos the call showed; a contact sheet is one image but many photos."""
    ctx.db.run(
        "INSERT INTO cloud_calls(ts, provider, model, purpose, contest_id, images, photos, input_tokens, output_tokens, seconds) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (time.time(), provider, res.model, purpose, cid, res.images, res.images if photos is None else photos,
         res.input_tokens, res.output_tokens, res.seconds),
    )  # fmt: skip


def usage(ctx: Ctx, cid: int) -> dict:
    c = get(ctx, cid)
    rows = ctx.db.all(
        "SELECT purpose, COUNT(*) n, SUM(images) images, SUM(photos) photos, SUM(input_tokens) i, SUM(output_tokens) o "
        "FROM cloud_calls WHERE contest_id=? GROUP BY purpose",
        (cid,),
    )
    by = {r["purpose"]: {"calls": r["n"], "images": r["images"], "photos": r["photos"], "input": r["i"], "output": r["o"]}
          for r in rows}  # fmt: skip
    total = sum(v["input"] + v["output"] for v in by.values())
    n_scope = scope_count(ctx, c["brief"])
    # What it would have cost to show every photo in scope to the external model once.
    baseline = n_scope * (estimate_image_tokens(ctx.settings.cloud.image_px) + 150)
    seen = ctx.db.val(
        "SELECT COUNT(*) FROM contest_scores WHERE contest_id=? AND (teacher IS NOT NULL OR triage IS NOT NULL OR final IS NOT NULL)",
        (cid,),
    )
    return {
        "by_purpose": by,
        "total_tokens": total,
        "images_sent": sum(v["images"] for v in by.values()),
        "photos_seen": seen or 0,
        "scope_photos": n_scope,
        "baseline_tokens": baseline,
        "saved_pct": round((1 - total / baseline) * 100, 1) if baseline and total else None,
    }


# --------------------------------------------------------------- step 1: coach

_PROBE = {
    "type": "object",
    "properties": {"zh": {"type": "string"}, "en": {"type": "string"}},
    "required": ["zh", "en"],
    "additionalProperties": False,
}
RUBRIC_SCHEMA = {
    "type": "object",
    "properties": {
        "criteria": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "weight": {"type": "integer"},
                    "description": {"type": "string"},
                    "high": {"type": "string"},
                    "low": {"type": "string"},
                },
                "required": ["name", "weight", "description", "high", "low"],
                "additionalProperties": False,
            },
        },
        "judge_brief": {"type": "string"},
        "pitfalls": {"type": "array", "items": {"type": "string"}},
        "ideal": {"type": "string"},
        "probes": {"type": "array", "items": _PROBE},
        "avoid": {"type": "array", "items": _PROBE},
        "plan": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["criteria", "judge_brief", "pitfalls", "ideal", "probes", "avoid", "plan"],
    "additionalProperties": False,
}

COACH_SYSTEM = (
    "你是資深的攝影比賽評審，也是攝影老師。你要為一場攝影比賽設計評分標準。"
    "這份標準不是給人看的：它會交給一個在個人電腦上執行的小型視覺模型，由它逐張替數百張照片打分數做初選。"
    "小模型的理解力有限，所以每一項標準都要具體、看得見、容易判斷，避免抽象的形容。全部用繁體中文。"
)

PROFILE_ZH = {"occasion": "比賽性質", "judges": "評審", "strictness": "主題的鬆緊", "goal": "參賽目標", "styles": "偏好的風格"}


def brief_text(c: dict, ctx: Ctx | None = None) -> str:
    """Everything the user told the wizard, as plain lines. Shared by the coach and the local judge."""
    b = c["brief"]
    lines = []
    for k, label in PROFILE_ZH.items():
        v = (b.get("profile") or {}).get(k)
        if v:
            lines.append(f"{label}：{'、'.join(v) if isinstance(v, list) else v}")
    for qa in (b.get("qa") or [])[:12]:
        if qa.get("q") and qa.get("a"):
            lines.append(f"問：{qa['q']}　答：{qa['a']}")
    if b.get("insight"):
        lines.append(f"從使用者挑的範例照片歸納出的偏好：{b['insight']}")
    ex = b.get("examples") or {}
    if ctx is not None and (ex.get("liked") or ex.get("disliked")):
        def caps(ids):
            if not ids:
                return []
            q = ",".join("?" * len(ids))
            return [r[0] for r in ctx.db.all(f"SELECT caption FROM photos WHERE id IN ({q}) AND caption IS NOT NULL", list(ids))]

        good, bad = caps(ex.get("liked") or [])[:6], caps(ex.get("disliked") or [])[:6]
        if good:
            lines.append("使用者認為符合的照片：" + "；".join(good))
        if bad:
            lines.append("使用者認為不符合的照片：" + "；".join(bad))
    return "\n".join(lines)


def _library_summary(ctx: Ctx, brief: dict) -> str:
    w, p = scope_sql(brief)
    cats = ctx.db.all(f"SELECT p.category c, COUNT(*) n FROM photos p WHERE {w} GROUP BY p.category ORDER BY n DESC", p)
    lines = ["相片庫概況（依內容分類的張數）：" + "、".join(f"{taxonomy.LABELS.get(r['c'], r['c'] or '未分類')} {r['n']}" for r in cats[:10])]
    caps = ctx.db.all(
        f"SELECT p.caption FROM photos p WHERE {w} AND p.caption IS NOT NULL ORDER BY p.prefilter DESC LIMIT 15", p
    )
    if caps:
        lines.append("其中幾張照片的內容：\n" + "\n".join(f"- {r['caption']}" for r in caps))
    return "\n".join(lines)


def _probes(items, limit: int) -> list[dict]:
    out = []
    for it in (items or [])[:limit]:
        zh = str(it.get("zh", "") if isinstance(it, dict) else it).strip()[:80]
        en = str(it.get("en", "") if isinstance(it, dict) else "").strip()[:160]
        if zh or en:
            out.append({"zh": zh or en, "en": en or zh})
    return out


def normalise_rubric(d: dict, source: str) -> dict:
    crit = []
    for i, c in enumerate((d.get("criteria") or [])[:6]):
        try:
            w = max(int(c.get("weight", 0)), 1)
        except Exception:
            w = 1
        crit.append({
            "key": f"c{i + 1}", "name": str(c.get("name", f"標準 {i + 1}"))[:20], "weight": w,
            "description": str(c.get("description", ""))[:200], "high": str(c.get("high", ""))[:200],
            "low": str(c.get("low", ""))[:200],
        })  # fmt: skip
    if len(crit) < 2:
        raise CloudError("模型回傳的評分標準不完整，請再試一次。")
    total = sum(c["weight"] for c in crit)
    for c in crit:
        c["weight"] = round(c["weight"] * 100 / total)
    crit[0]["weight"] += 100 - sum(c["weight"] for c in crit)  # rounding remainder
    return {
        "criteria": crit,
        "judge_brief": str(d.get("judge_brief") or DEFAULT_RUBRIC["judge_brief"])[:600],
        "pitfalls": [str(x)[:60] for x in (d.get("pitfalls") or [])][:8],
        "ideal": str(d.get("ideal", ""))[:300],
        "probes": _probes(d.get("probes"), 12),
        "avoid": _probes(d.get("avoid"), 5),
        "plan": [str(x)[:200] for x in (d.get("plan") or [])][:6],
        "source": source,
    }


def _local_probes(ctx: Ctx, c: dict) -> list[dict]:
    """Offline: the on-device model writes the picture descriptions. Falls back to the theme itself."""
    theme = c["brief"]["theme"]
    if not theme:
        return []
    schema = {"type": "object", "properties": {"probes": {"type": "array", "items": _PROBE}}, "required": ["probes"],
              "additionalProperties": False}  # fmt: skip
    user = (
        f"攝影比賽的主題是「{theme}」。\n{brief_text(c, ctx)}\n\n"
        "請寫出 6～8 個符合這個主題的照片可能呈現的畫面，要涵蓋不同的詮釋方式。"
        "每個用一句具體的畫面描述：zh 用繁體中文，en 用英文（像圖片說明那樣，例如 an empty street at dawn with soft light）。"
    )
    try:
        d = local_vlm.LocalVLM(ctx.settings.local, role="judge").chat_json("你是攝影比賽的策展人，只輸出 JSON。", user, None, schema, max_tokens=700)
        got = _probes(d.get("probes"), 10)
        if got:
            return got
    except local_vlm.LocalModelError:
        pass
    return [{"zh": theme, "en": theme}]


def coach(ctx: Ctx, cid: int, use_cloud: bool = True, engine: str | None = None) -> dict:
    """A rubric for this contest, written by the external model (cloud), the on-device model (local), or the built-in one.

    The on-device model is also shown the general rules from its own notebook, so the rubric and what it has learned
    in seminars do not pull against each other; it carries the notebook into the scoring anyway.
    """
    c = get(ctx, cid)
    b = c["brief"]
    engine = engine or ("cloud" if use_cloud else "builtin")
    if engine not in ENGINES["rubric"]:
        raise ValueError(engine)
    if engine == "builtin":
        rubric = {**DEFAULT_RUBRIC, "probes": _local_probes(ctx, c), "avoid": [], "plan": []}
    else:
        known = brief_text(c, ctx)
        user = (
            f"比賽名稱：{c['name']}\n比賽主題：{b['theme'] or '（未指定，一般攝影比賽）'}\n"
            f"比賽規則：{b['rules'] or '（無）'}\n主辦單位或評審重視的地方：{b['notes'] or '（未說明）'}\n"
            + (f"\n參賽者在問答中提供的資訊：\n{known}\n" if known else "")
            + f"\n{_library_summary(ctx, b)}\n\n"
            "請設計 4～6 項評分標準：\n"
            "- weight 是比重，全部加起來 100；要反映上面的評審類型和參賽目標。沒有特別說明時，"
            "意境、情感、故事性這類決定作品能不能打動評審的面向，比重不要低於技術面。\n"
            "- description 用一句話說明這項在看什麼。\n"
            "- high 描述 9～10 分的照片長什麼樣子，low 描述 1～3 分的樣子，都要是畫面上看得出來的特徵。\n"
            "- judge_brief：給小模型的評審須知，200 字以內，直接告訴它要怎麼看、常見的誤判要怎麼避免、分數要怎麼拉開差距。\n"
            "- pitfalls：這個主題常見的扣分點。\n"
            "- ideal：一句話描述理想的得獎作品。\n"
            "- probes：8～12 個「可能得獎的照片會呈現的畫面」，用來從幾千張照片裡用文字比對找出候選。"
            "要涵蓋這個主題的不同詮釋方式，彼此不要重複。它們是用來找出相片庫裡「其他」同類的照片，"
            "所以要寫一類畫面的共通特徵，不要照抄上面列出的個別照片。每個都是一句具體的畫面描述："
            "zh 用繁體中文，en 用英文（像圖片說明，例如 an empty street at dawn with soft light）。\n"
            "- avoid：3～5 個明顯離題或會被扣分的畫面，格式同上。\n"
            "- plan：用 3～5 句白話，告訴參賽者你會怎麼評他的照片（最重視什麼、什麼會扣分），讓他確認你理解得對不對。"
        )
        if engine == "local":
            from . import notebook

            rules = notebook.lines(notebook.general(notebook.current(ctx, "judge")["rules"]))
            if rules:
                user += f"\n\n你在研習中整理出的評審原則（評分時也會帶著，評分標準不要和它們衝突）：\n{rules}"
            judge = LocalJudge(ctx)
            res = judge.generate(system=COACH_SYSTEM, parts=[user], schema=RUBRIC_SCHEMA, max_tokens=3000)
            rubric = normalise_rubric(res.data, f"local:{res.model}")
        else:
            prov = get_provider(ctx.settings)
            res = prov.generate(system=COACH_SYSTEM, parts=[user], schema=RUBRIC_SCHEMA, max_tokens=8000)
            log_call(ctx, res, prov.name, "coach", cid)
            rubric = normalise_rubric(res.data, f"{prov.name}:{res.model}")
        if not rubric["probes"] and b["theme"]:
            rubric["probes"] = [{"zh": b["theme"], "en": b["theme"]}]
    rubric["id"] = hashlib.sha1(json.dumps(rubric, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:10]
    # A new rubric invalidates every score made with the old one.
    with ctx.db.tx() as conn:
        conn.execute("DELETE FROM contest_scores WHERE contest_id=?", (cid,))
        conn.execute(
            "UPDATE contests SET rubric=?, calibration=NULL, summary=NULL WHERE id=?",
            (json.dumps(rubric, ensure_ascii=False), cid),
        )
    return rubric


# --------------------------------------------------------- step 2: local judge


def _score_schema(rubric: dict, extra: dict[str, dict]) -> dict:
    props = {c["key"]: {"type": "integer"} for c in rubric["criteria"]}
    props.update(extra)
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


def _criteria_text(rubric: dict) -> str:
    return "\n".join(
        f"- {c['key']}「{c['name']}」（比重 {c['weight']}%）：{c['description']} 高分：{c['high']} 低分：{c['low']}"
        for c in rubric["criteria"]
    )


def weighted_total(rubric: dict, scores: dict) -> float:
    return round(sum(c["weight"] * local_vlm.clamp_score(scores.get(c["key"])) for c in rubric["criteria"]) / 10.0, 1)


def _anchors(ctx: Ctx, cid: int) -> str:
    """Three photos the senior judge has scored (high, middle, low), described in words, as reference points."""
    rows = ctx.db.all(
        "SELECT p.caption, s.teacher, s.teacher_total FROM contest_scores s JOIN photos p ON p.id=s.photo_id "
        "WHERE s.contest_id=? AND s.teacher IS NOT NULL AND p.caption IS NOT NULL ORDER BY s.teacher_total DESC",
        (cid,),
    )
    if len(rows) < 3:
        return ""
    picks = [rows[0], rows[len(rows) // 2], rows[-1]]
    return "\n".join(
        f"- 「{r['caption']}」→ {r['teacher_total']:.0f} 分。{json.loads(r['teacher']).get('comment', '')}" for r in picks
    )


def local_prompt(c: dict, ctx: Ctx | None = None, pid: int | None = None) -> tuple[str, str]:
    rubric, b = c["rubric"], c["brief"]
    system = rubric["judge_brief"] + "\n只輸出 JSON，用繁體中文。"
    if ctx is not None:  # what it has learned in seminars, about photographs in general; this contest's own notes follow
        from . import seminar

        system += seminar.guide(ctx, pid)
    notes = (c.get("calibration") or {}).get("notes")
    if notes:
        system += f"\n\n資深評審看過你之前的評分後給的提醒，請照著修正：\n{notes}"
        anchors = _anchors(ctx, c["id"]) if ctx is not None else ""
        if anchors:
            system += f"\n\n資深評審實際給過的分數，當作你的參考基準：\n{anchors}"
    known = brief_text(c, ctx)
    user = (
        f"比賽主題：{b['theme'] or '一般攝影比賽'}\n"
        + (f"關於這場比賽：\n{known}\n" if known else "")
        + f"\n評分標準（每項 1～10 分）：\n{_criteria_text(rubric)}\n\n"
        "請為這張照片的每一項打分數，並在 reason 用一句話說出它最主要的優點或缺點。"
    )
    return system, user


def score_local(ctx: Ctx, cid: int, progress: Progress = lambda *a: None, cancelled: Cancelled = lambda: False,
                rescore: bool = False) -> dict:  # fmt: skip
    c = get(ctx, cid)
    if not c["rubric"]:
        raise ValueError("請先產生評分標準。")
    rubric = c["rubric"]
    ranked = rank_candidates(ctx, c)[: int(c["brief"]["sizes"]["pool"])]
    why = {d["id"]: d for d in ranked}
    pool = [d["id"] for d in ranked]
    done_ids = set()
    if not rescore:
        # A photo edited since it was judged is judged again: the score should be for what it looks like now.
        done_ids = {r["photo_id"] for r in ctx.db.all(
            "SELECT photo_id, local_look FROM contest_scores WHERE contest_id=? AND local IS NOT NULL", (cid,))
            if (r["local_look"] or "") == ctx.look_key(r["photo_id"])}  # fmt: skip
    todo = [pid for pid in pool if pid not in done_ids]
    vlm = local_vlm.LocalVLM(ctx.settings.local, role="judge")
    schema = _score_schema(rubric, {"reason": {"type": "string"}})
    px = ctx.settings.local.image_px
    n, failed, t0 = 0, 0, time.time()
    progress(0, len(todo), f"地端評審（{vlm.model}）")
    for pid in todo:
        if cancelled():
            break
        system, user = local_prompt(c, ctx, pid)  # per photo: the notebook's rules are chosen for the photo in hand
        try:
            d = vlm.chat_json(system, user, [ctx.look_bytes(pid, px)], schema, max_tokens=400)
        except local_vlm.LocalModelError:
            failed += 1
            if failed >= 5 and n == 0:
                raise  # nothing works: surface the reason instead of grinding through the pool
            continue
        except OSError:
            failed += 1
            continue
        scores = {cr["key"]: local_vlm.clamp_score(d.get(cr["key"])) for cr in rubric["criteria"]}
        rec = {"scores": scores, "reason": str(d.get("reason", "")).strip()[:200], "model": vlm.model,
               # why this photo was a candidate at all: which reading of the theme it matched, and how well
               "theme": why[pid]["theme"], "probe": why[pid]["probe"], "pref": why[pid]["pref"]}  # fmt: skip
        ctx.db.run(
            "INSERT INTO contest_scores(contest_id, photo_id, local, local_total, local_look) VALUES (?,?,?,?,?) "
            "ON CONFLICT(contest_id, photo_id) DO UPDATE SET local=excluded.local, local_total=excluded.local_total, "
            "local_look=excluded.local_look",
            (cid, pid, json.dumps(rec, ensure_ascii=False), weighted_total(rubric, scores), ctx.look_key(pid)),
        )
        n += 1
        per = (time.time() - t0) / n
        progress(n + failed, len(todo), f"地端評審（{vlm.model}，每張約 {per:.1f} 秒）")
    out = {"scored": n, "failed": failed, "pool": len(pool), "seconds": round(time.time() - t0, 1)}
    if c.get("calibration") and n:
        # The teacher's scores are already paid for: refit against them at no token cost.
        cal = refit(ctx, cid, "依提醒重評" if rescore else "補評")
        out["agreement"] = cal["rounds"][-1]["agreement"]
    return out


# -------------------------------------------------------- step 3: calibration


def spearman(a, b) -> float | None:
    a, b = np.asarray(a, dtype=float), np.asarray(b, dtype=float)
    if len(a) < 3 or a.std() == 0 or b.std() == 0:
        return None

    def rank(x):
        order = x.argsort()
        r = np.empty(len(x))
        r[order] = np.arange(len(x), dtype=float)
        for v in np.unique(x):  # average the ranks of ties
            m = x == v
            r[m] = r[m].mean()
        return r

    return round(float(np.corrcoef(rank(a), rank(b))[0, 1]), 3)


def calibration_sample(ctx: Ctx, cid: int, n: int) -> list[int]:
    """Which photos the teacher should see: the likely finalists plus an even spread of the rest."""
    rows = ctx.db.all(
        "SELECT photo_id FROM contest_scores WHERE contest_id=? AND local_total IS NOT NULL ORDER BY local_total DESC, photo_id",
        (cid,),
    )
    ids = [r[0] for r in rows]
    if len(ids) <= n:
        return ids
    top = ids[: n // 3]
    rest = ids[n // 3 :]
    idx = np.linspace(0, len(rest) - 1, n - len(top)).round().astype(int)
    return top + [rest[i] for i in sorted(set(idx.tolist()))]


TEACHER_SYSTEM = (
    "你是資深的攝影比賽評審。請依照給定的評分標準，嚴格而一致地為每張照片評分。"
    "分數要有鑑別度：一般的生活照 4～5 分，只有真正出色的作品才給 8 分以上。全部用繁體中文。"
)


def _teacher_schema(rubric: dict, extra: dict[str, dict]) -> dict:
    item = _score_schema(rubric, {"id": {"type": "integer"}, **extra})
    return {
        "type": "object",
        "properties": {"photos": {"type": "array", "items": item}},
        "required": ["photos"],
        "additionalProperties": False,
    }


def _photo_parts(ctx: Ctx, ids: list[int], px: int | None = None) -> list:
    parts = []
    px = px or ctx.settings.cloud.image_px
    for pid in ids:
        parts += [f"照片編號 {pid}：", Img(ctx.look_bytes(pid, px))]
    return parts


def _features(ctx: Ctx, cid: int, rubric: dict) -> tuple[list[int], np.ndarray]:
    rows = ctx.db.all(
        "SELECT s.photo_id, s.local, p.aesthetic, p.tech FROM contest_scores s JOIN photos p ON p.id=s.photo_id "
        "WHERE s.contest_id=? AND s.local IS NOT NULL ORDER BY s.photo_id",
        (cid,),
    )
    keys = [c["key"] for c in rubric["criteria"]]
    ids, X = [], []
    for r in rows:
        sc = json.loads(r["local"])["scores"]
        ids.append(r["photo_id"])
        X.append([float(sc.get(k, 5)) for k in keys] + [(r["aesthetic"] or 50.0) / 10.0, (r["tech"] or 50.0) / 10.0])
    return ids, np.array(X, dtype=float).reshape(len(ids), len(keys) + 2)


def fit_calibration(X: np.ndarray, local_total: np.ndarray, y: np.ndarray) -> dict:
    """Map local scores onto the teacher's scale. Picks the simplest model that predicts held-out photos best."""
    n = len(y)

    def ridge(Xa, ya, lam=3.0):
        mu, sd = Xa.mean(axis=0), Xa.std(axis=0) + 1e-6
        Z = (Xa - mu) / sd
        w = np.linalg.solve(Z.T @ Z + lam * np.eye(Z.shape[1]), Z.T @ (ya - ya.mean()))
        return {"kind": "ridge", "mu": mu.tolist(), "sd": sd.tolist(), "w": w.tolist(), "b": float(ya.mean())}

    def linear(ta, ya):
        if ta.std() < 1e-6:
            return {"kind": "linear", "a": 0.0, "b": float(ya.mean())}
        a, b = np.polyfit(ta, ya, 1)
        return {"kind": "linear", "a": float(max(a, 0.0)), "b": float(b)}

    cands = {"identity": None, "linear": None, "ridge": None}
    loo = {k: np.zeros(n) for k in cands}
    for i in range(n):
        m = np.arange(n) != i
        loo["identity"][i] = local_total[i]
        loo["linear"][i] = predict(linear(local_total[m], y[m]), X[i : i + 1], local_total[i : i + 1])[0]
        loo["ridge"][i] = predict(ridge(X[m], y[m]), X[i : i + 1], local_total[i : i + 1])[0]
    mae = {k: float(np.abs(v - y).mean()) for k, v in loo.items()}
    # Prefer the simpler model unless the richer one is clearly better on held-out photos.
    best = "identity"
    if mae["linear"] < mae[best] - 0.5:
        best = "linear"
    if n >= 10 and mae["ridge"] < mae[best] - 1.0:
        best = "ridge"
    model = {"identity": {"kind": "identity"}, "linear": linear(local_total, y), "ridge": ridge(X, y)}[best]
    return {
        "model": model,
        "mae": {k: round(v, 1) for k, v in mae.items()},
        "agreement_before": spearman(local_total, y),
        "agreement_after": spearman(loo[best], y),
        "n": n,
    }


def predict(model: dict, X: np.ndarray, local_total: np.ndarray) -> np.ndarray:
    if model["kind"] == "ridge":
        Z = (X - np.array(model["mu"])) / np.array(model["sd"])
        out = Z @ np.array(model["w"]) + model["b"]
    elif model["kind"] == "linear":
        out = model["a"] * local_total + model["b"]
    else:
        out = local_total.astype(float)
    return np.clip(out, 0.0, 100.0)


def apply_calibration(ctx: Ctx, cid: int) -> None:
    c = get(ctx, cid)
    cal = c.get("calibration")
    if not cal:
        return
    ids, X = _features(ctx, cid, c["rubric"])
    if not ids:
        return
    totals = {r[0]: r[1] for r in ctx.db.all(
        "SELECT photo_id, local_total FROM contest_scores WHERE contest_id=? AND local IS NOT NULL", (cid,))}  # fmt: skip
    teacher = {r[0]: r[1] for r in ctx.db.all(
        "SELECT photo_id, teacher_total FROM contest_scores WHERE contest_id=? AND teacher_total IS NOT NULL", (cid,))}  # fmt: skip
    pred = predict(cal["model"], X, np.array([totals[i] for i in ids]))
    # Where the teacher has already spoken, its score stands.
    ctx.db.many(
        "UPDATE contest_scores SET calibrated=? WHERE contest_id=? AND photo_id=?",
        [(round(float(teacher.get(pid, p)), 1), cid, pid) for pid, p in zip(ids, pred)],
    )


CRITIQUE = ("strengths", "weaknesses", "title", "edit")
CRITIQUE_GUIDE = (
    "- 每一項標準的分數\n- strengths：最打動人的地方\n- weaknesses：最可能被評審扣分的地方\n"
    "- title：適合投稿用的作品名稱（8 字以內）\n- edit：一句話說明投稿前的後製方向，不需要就寫「不需調整」\n"
    "- adjust：把 edit 的方向寫成可以直接套用的調整。只能做整體調整、裁切和轉正，要符合比賽規則，"
    "並且克制：不需要的項目給 0。\n"
)


def _critique_schema(rubric: dict) -> dict:
    from . import retouch  # imported here: retouch itself depends on this module

    return _teacher_schema(rubric, {**{k: {"type": "string"} for k in CRITIQUE}, "adjust": retouch.ADJUST_SCHEMA})


def _critique(ctx: Ctx, rubric: dict, ph: dict, model: str) -> tuple[dict, float]:
    """One photo's full critique as stored. Also keeps the suggested edit for the editor."""
    from . import retouch

    scores = {cr["key"]: local_vlm.clamp_score(ph.get(cr["key"])) for cr in rubric["criteria"]}
    rec = {"scores": scores, "model": model, **{k: str(ph.get(k, "")).strip()[:300] for k in CRITIQUE}}
    rec["comment"] = "；".join(x for x in (rec["strengths"], rec["weaknesses"]) if x)[:400]
    try:
        retouch.store_cloud_adjust(ctx, ph["id"], ph.get("adjust"), rec["edit"], model)
    except OSError:
        pass  # original missing: the critique is still worth keeping
    return rec, weighted_total(rubric, scores)


def _answers(got: list[tuple[dict, dict, str]], batch: list[int]) -> dict[int, list[tuple[dict, dict, str]]]:
    """Each photo's critiques, the lead's first. A lone photo is taken to be the one asked about, whatever id came back."""
    out: dict[int, list] = {}
    valid = set(batch)
    for m, data, model in got:
        items = [ph for ph in data.get("photos", []) if isinstance(ph, dict)]
        if len(batch) == 1 and items and not any(ph.get("id") == batch[0] for ph in items):
            items = [{**items[0], "id": batch[0]}]  # small models get the number wrong; there was only one photo
        for ph in items:
            if ph.get("id") in valid and all(x[0] is not m for x in out.get(ph["id"], [])):
                out.setdefault(ph["id"], []).append((m, ph, model))
    return out


def _combined(ctx: Ctx, rubric: dict, answers: list[tuple[dict, dict, str]]) -> tuple[dict, float]:
    """One critique from one judge or several: the lead's words, everyone's scores averaged."""
    m0, ph0, model0 = answers[0]
    rec, total = _critique(ctx, rubric, ph0, model0)
    rec["by"] = m0["name"]
    if len(answers) > 1:
        per = []
        for m, ph, _ in answers:
            sc = {cr["key"]: local_vlm.clamp_score(ph.get(cr["key"])) for cr in rubric["criteria"]}
            per.append((m, sc, weighted_total(rubric, sc), str(ph.get("strengths", "")).strip()[:160]))
        rec["scores"] = {cr["key"]: round(sum(x[1][cr["key"]] for x in per) / len(per), 1) for cr in rubric["criteria"]}
        total = round(sum(x[2] for x in per) / len(per), 1)
        rec["panel"] = [{"name": m["name"], "total": t, "strengths": st} for m, _, t, st in per]
    return rec, total


def calibrate(ctx: Ctx, cid: int, progress: Progress = lambda *a: None, cancelled: Cancelled = lambda: False) -> dict:
    c = get(ctx, cid)
    rubric = c["rubric"]
    engine = engines(c)["calibrate"]
    if engine == "skip":
        raise ValueError("這場比賽設定成不校準。要校準，先在「評審方式」選外部模型或評審團。")
    sample = calibration_sample(ctx, cid, int(c["brief"]["sizes"]["calibration"]))
    if len(sample) < 4:
        raise ValueError("地端評分的照片太少，無法校準。請先完成地端評審。")
    jury = Jury(ctx, engine, cid)
    from . import retouch

    # The full critique is asked for now, so a photo judged here never has to be uploaded again for the finals.
    schema = _critique_schema(rubric)
    intro = (
        f"比賽主題：{c['brief']['theme'] or '一般攝影比賽'}\n比賽規則：{c['brief']['rules'] or '（無）'}\n\n"
        f"評分標準（每項 1～10 分）：\n{_criteria_text(rubric)}\n\n"
        f"以下每張照片前面都有編號。請逐張評審：\n{CRITIQUE_GUIDE}{retouch.ADJUST_GUIDE}\n回傳的 id 必須是照片編號。"
    )
    batches = [sample[i : i + TEACHER_BATCH] for i in range(0, len(sample), TEACHER_BATCH)]
    got = 0
    progress(0, len(sample), f"外部評審校準（{jury.name}）")
    for batch in batches:
        if cancelled():
            break
        answers = _answers(jury.ask("calibrate", TEACHER_SYSTEM, [intro, *_photo_parts(ctx, batch, jury.px)], schema, photos=len(batch)), batch)
        for pid, ans in answers.items():
            rec, total = _combined(ctx, rubric, ans)
            ctx.db.run(
                "UPDATE contest_scores SET teacher=?, teacher_total=?, teacher_look=? WHERE contest_id=? AND photo_id=?",
                (json.dumps(rec, ensure_ascii=False), total, ctx.look_key(pid), cid, pid),
            )
            got += 1
        progress(got, len(sample), f"外部評審校準（{jury.name}）")

    rows = _paired(ctx, cid)
    if len(rows) < 4:
        raise CloudError("外部模型回傳的評分太少，無法校準，請再試一次。")
    cal = _fit(ctx, cid, rubric, rows)
    cal.update({"provider": jury.name, "engine": engine, "at": time.time(), "rounds": [_round(cal, "第一輪")]})

    # Second, text-only pass: the lead teacher reads both sets of scores and coaches the local judge.
    try:
        cal["notes"], cal["observations"] = _coach_notes(ctx, cid, c, rows, jury)
    except CloudError:
        cal["notes"], cal["observations"] = "", []
    _save(ctx, cid, calibration=cal)
    apply_calibration(ctx, cid)
    return cal


def _paired(ctx: Ctx, cid: int):
    return ctx.db.all(
        "SELECT s.photo_id, s.local, s.local_total, s.teacher, s.teacher_total FROM contest_scores s "
        "WHERE s.contest_id=? AND s.teacher_total IS NOT NULL AND s.local IS NOT NULL ORDER BY s.photo_id",
        (cid,),
    )


def _fit(ctx: Ctx, cid: int, rubric: dict, rows) -> dict:
    ids, X = _features(ctx, cid, rubric)
    pos = {pid: i for i, pid in enumerate(ids)}
    sel = [pos[r["photo_id"]] for r in rows]
    y = np.array([r["teacher_total"] for r in rows], dtype=float)
    lt = np.array([r["local_total"] for r in rows], dtype=float)
    cal = fit_calibration(X[sel], lt, y)
    cal["sample"] = [r["photo_id"] for r in rows]
    return cal


def _round(cal: dict, label: str) -> dict:
    return {"label": label, "agreement": cal["agreement_before"], "mae": cal["mae"]["identity"], "at": time.time()}


def refit(ctx: Ctx, cid: int, label: str) -> dict:
    """Re-measure the local judge against the teacher's existing scores. Costs no tokens."""
    c = get(ctx, cid)
    old = c["calibration"]
    rows = _paired(ctx, cid)
    if len(rows) < 4:
        return old
    cal = {**old, **_fit(ctx, cid, c["rubric"], rows)}
    cal["rounds"] = [*old.get("rounds", []), _round(cal, label)]
    _save(ctx, cid, calibration=cal)
    apply_calibration(ctx, cid)
    return cal


def _coach_notes(ctx: Ctx, cid: int, c: dict, rows, jury: "Jury") -> tuple[str, list[str]]:
    rubric = c["rubric"]
    names = "、".join(f"{cr['key']}={cr['name']}" for cr in rubric["criteria"])
    lines = []
    for r in rows:
        lo, te = json.loads(r["local"]), json.loads(r["teacher"])
        lines.append(
            f"照片 {r['photo_id']}｜初審 {r['local_total']:.0f} 分 {lo['scores']}「{lo['reason']}」"
            f"｜你 {r['teacher_total']:.0f} 分 {te['scores']}「{te['comment']}」"
        )
    user = (
        f"比賽主題：{c['brief']['theme'] or '一般攝影比賽'}\n評分項目：{names}\n\n"
        "下面是同一批照片的兩組評分：「初審」是一個在個人電腦上執行的小型視覺模型打的，「你」是你剛才打的。\n"
        + "\n".join(lines)
        + "\n\n請比較兩者，找出初審模型有系統的偏差（例如哪一項普遍給太高、哪類照片被高估或低估、分數是否都擠在一起）。\n"
        "- notes：直接寫給初審模型看的修正提醒，150 字以內，要具體可執行，它之後評其他照片時會照著做。\n"
        "- observations：2～4 點給使用者看的觀察，說明初審模型和你的差異。"
    )
    schema = {
        "type": "object",
        "properties": {"notes": {"type": "string"}, "observations": {"type": "array", "items": {"type": "string"}}},
        "required": ["notes", "observations"],
        "additionalProperties": False,
    }
    got = jury.ask("coach_notes", TEACHER_SYSTEM, [user], schema, max_tokens=6000, lead_only=True)
    if not got:
        return "", []
    d = got[0][1]
    return str(d.get("notes", ""))[:500], [str(x)[:200] for x in d.get("observations", [])][:5]


# ------------------------------------------------------------- step 4: finals


def _by_score(ctx: Ctx, cid: int):
    return ctx.db.all(
        "SELECT s.photo_id, COALESCE(s.calibrated, s.local_total) score, p.event_id, p.flag, s.triage FROM contest_scores s "
        "JOIN photos p ON p.id=s.photo_id WHERE s.contest_id=? AND s.local_total IS NOT NULL "
        "ORDER BY (p.flag='pick') DESC, score DESC, s.photo_id",
        (cid,),
    )


def _cap(rows, cap: int, limit: int) -> list[int]:
    """At most `cap` photos per event (0 = no cap). Photos the user picked are exempt."""
    per_event: dict = {}
    out = []
    for r in rows:
        if cap and r["flag"] != "pick":
            if per_event.get(r["event_id"], 0) >= cap:
                continue
            per_event[r["event_id"]] = per_event.get(r["event_id"], 0) + 1
        out.append(r["photo_id"])
        if len(out) >= limit:
            break
    return out


def triage_size(c: dict, scored: int) -> int:
    """How many candidates the external model glances at on contact sheets before the finals.

    The less the two judges agreed during calibration, the wider the net: tokens are
    spent where the on-device judge is least trustworthy.
    """
    sizes = c["brief"]["sizes"]
    base, finals_n = int(sizes.get("triage") or 0), int(sizes["finals"])
    if base <= 0 or scored <= finals_n:
        return 0
    rounds = (c.get("calibration") or {}).get("rounds") or []
    agree = rounds[-1].get("agreement") if rounds else None
    factor = 1.0 if agree is None or agree >= 0.7 else 1.5 if agree >= 0.5 else 2.0
    return min(int(math.ceil(base * factor / SHEET_TILES) * SHEET_TILES), scored)


def triage_candidates(ctx: Ctx, cid: int) -> list[int]:
    c = get(ctx, cid)
    rows = _by_score(ctx, cid)
    return [r["photo_id"] for r in rows[: triage_size(c, len(rows))]]


def finalists(ctx: Ctx, cid: int) -> list[int]:
    """Who goes to the finals: the external model's picks from the contact sheets if it has made them, else the top scores."""
    c = get(ctx, cid)
    b = c["brief"]
    rows = _by_score(ctx, cid)
    picked = [(json.loads(r["triage"]), r) for r in rows if r["triage"]]
    picked = [r for t, r in sorted(picked, key=lambda x: x[0].get("rank") or 999) if t.get("picked")]
    limit, cap = int(b["sizes"]["finals"]), int(b.get("max_per_event") or 0)
    if picked:
        return _cap(picked, cap, limit)
    return _cap(rows, cap, limit)


def _triage(ctx: Ctx, c: dict, ids: list[int], jury: "Jury", cancelled: Cancelled) -> None:
    """The external model looks at numbered contact sheets and names the photos worth a full-size look."""
    from PIL import Image

    from . import editing, imaging

    cid, rubric, b = c["id"], c["rubric"], c["brief"]
    q = ",".join("?" * len(ids))
    info = {r["id"]: dict(r) for r in ctx.db.all(
        f"SELECT p.id, p.caption, p.vlm, p.light, COALESCE(s.calibrated, s.local_total) score FROM photos p "
        f"JOIN contest_scores s ON s.photo_id=p.id AND s.contest_id=? WHERE p.id IN ({q})", (cid, *ids))}  # fmt: skip
    number = {pid: i + 1 for i, pid in enumerate(ids)}
    want = int(b["sizes"]["finals"])
    known = brief_text(c, ctx)
    parts: list = [
        f"比賽主題：{b['theme'] or '一般攝影比賽'}\n比賽規則：{b['rules'] or '（無）'}\n"
        + (f"關於這場比賽：\n{known}\n" if known else "")
        + f"理想的得獎作品：{rubric.get('ideal', '')}\n評分重點：" + "、".join(f"{x['name']} {x['weight']}%" for x in rubric["criteria"])
        + f"\n\n下面是初選出來的 {len(ids)} 張候選照片，以縮圖總表呈現，每張的左上角有編號，總表下方有每張的文字說明。"
        "縮圖看不出清晰度，清晰度已經由程式檢查過，請專注在主題、畫面的衝擊力、構圖和氛圍。\n"
        f"請挑出最多 {want} 張最值得進入決選的照片，依優先順序排列，彼此不要太相似；why 用一句話說明理由。"
    ]
    for k in range(0, len(ids), SHEET_TILES):
        chunk = ids[k : k + SHEET_TILES]
        tiles = [Image.open(ctx.look_thumb(pid)) for pid in chunk]
        sheet = editing.contact_sheet(tiles, [number[pid] for pid in chunk])
        parts += [f"總表 {k // SHEET_TILES + 1}：", Img(imaging.jpeg_bytes(sheet, 85))]
        cards = [local_vlm.card(info[pid], "初審 %.0f 分" % info[pid]["score"]) for pid in chunk]
        parts.append("\n".join(f"{number[pid]}. {text}" for pid, text in zip(chunk, cards)))
    schema = {
        "type": "object",
        "properties": {
            "picks": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"no": {"type": "integer"}, "why": {"type": "string"}},
                    "required": ["no", "why"],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["picks"],
        "additionalProperties": False,
    }
    got = jury.ask("triage", TEACHER_SYSTEM, parts, schema, photos=len(ids), lead_only=True)  # a glance: one teacher is enough
    by_no = {n: pid for pid, n in number.items()}
    out: dict[int, dict] = {pid: {"picked": False, "no": number[pid]} for pid in ids}
    rank = 0
    for it in (got[0][1] if got else {}).get("picks", []):
        pid = by_no.get(it.get("no"))
        if pid is None or out[pid]["picked"]:
            continue
        rank += 1
        out[pid] = {"picked": True, "no": number[pid], "rank": rank, "why": str(it.get("why", ""))[:200]}
    if rank < min(3, want):
        raise CloudError("外部模型沒有從總表挑出足夠的照片，請再試一次。")
    ctx.db.many(
        "UPDATE contest_scores SET triage=? WHERE contest_id=? AND photo_id=?",
        [(json.dumps(v, ensure_ascii=False), cid, pid) for pid, v in out.items()],
    )


def outgoing(ctx: Ctx, cid: int, step: str) -> dict:
    """What the next external step will upload, and roughly what it will cost. Shown before the user agrees."""
    c = get(ctx, cid)
    sizes = c["brief"]["sizes"]
    one = estimate_image_tokens(ctx.settings.cloud.image_px)
    sheet = estimate_image_tokens(1568)
    if step not in ("calibrate", "finals"):
        raise KeyError(step)
    engine = engines(c)[step]
    judges = _judges(ctx, engine)
    n = max(len(judges), 1)
    base = {"engine": engine, "judges": judges}
    if step == "calibrate":
        ids = calibration_sample(ctx, cid, int(sizes["calibration"]))
        return {**base, "photo_ids": ids, "mode": "full", "est_tokens": n * len(ids) * (one + 450) + 3500}
    if engine == "local":
        ids = finalists(ctx, cid)
        return {**base, "photo_ids": ids, "mode": "local", "est_tokens": 0}
    tri = triage_candidates(ctx, cid)
    if tri:
        sheets = math.ceil(len(tri) / SHEET_TILES)
        full = min(int(sizes["finals"]), len(tri))
        est = sheets * sheet + len(tri) * 90 + n * (full * (one + 450) + sheet) + 4000  # the contact sheets go to the lead only
        return {**base, "photo_ids": tri, "mode": "sheets", "sheets": sheets, "full": full, "est_tokens": est}
    ids = finalists(ctx, cid)
    return {**base, "photo_ids": ids, "mode": "full", "est_tokens": n * (len(ids) * (one + 450) + sheet) + 3000}


def _judges(ctx: Ctx, engine: str) -> list[str]:
    """Who would judge, by name, without calling anyone."""
    from . import cloud, seminar

    if engine == "local":
        return [f"地端 {local_vlm.LocalVLM(ctx.settings.local, role='judge').model}"]
    if engine == "panel":
        return [t["name"] + ("" if t["ready"] else "（還不能用）") for t in seminar._panel(ctx)]
    try:
        return [cloud.describe(cloud.spec_of(ctx.settings))]
    except CloudError:
        return []


def finals(ctx: Ctx, cid: int, progress: Progress = lambda *a: None, cancelled: Cancelled = lambda: False) -> dict:
    """Contact-sheet triage, full-size critique of the chosen few, then a side-by-side jury round."""
    from PIL import Image

    from . import editing, imaging, retouch

    c = get(ctx, cid)
    rubric, b = c["rubric"], c["brief"]
    if not ctx.db.val("SELECT COUNT(*) FROM contest_scores WHERE contest_id=? AND local_total IS NOT NULL", (cid,)):
        raise ValueError("還沒有入圍照片。請先完成地端評審。")
    engine = engines(c)["finals"]
    jury = Jury(ctx, engine, cid)
    who = "地端決選" if jury.local else "外部評審決選"
    ctx.db.run("UPDATE contest_scores SET final=NULL, final_total=NULL, final_rank=NULL, triage=NULL WHERE contest_id=?", (cid,))

    tri = [] if jury.local else triage_candidates(ctx, cid)  # a small model cannot read sixteen numbered thumbnails reliably
    if tri:
        progress(0, 3, f"外部評審看縮圖總表（{len(tri)} 張候選，{jury.name}）")
        _triage(ctx, c, tri, jury, cancelled)
        if cancelled():
            return {"cancelled": True}
    ids = finalists(ctx, cid)

    # A photo the same judges already critiqued during calibration is not uploaded a second time.
    # Unless it has been edited since: then what was critiqued is no longer what would be entered.
    same = (c.get("calibration") or {}).get("engine", "cloud") == engine
    seen = {r["photo_id"]: (json.loads(r["teacher"]), r["teacher_total"]) for r in ctx.db.all(
        "SELECT photo_id, teacher, teacher_total, teacher_look FROM contest_scores WHERE contest_id=? AND teacher IS NOT NULL", (cid,))
        if same and (r["teacher_look"] or "") == ctx.look_key(r["photo_id"])}  # fmt: skip
    reused = [pid for pid in ids if pid in seen and "strengths" in seen[pid][0]]
    for pid in reused:
        rec, total = seen[pid]
        ctx.db.run("UPDATE contest_scores SET final=?, final_total=?, final_look=? WHERE contest_id=? AND photo_id=?",
                   (json.dumps(rec, ensure_ascii=False), total, ctx.look_key(pid), cid, pid))  # fmt: skip
    todo = [pid for pid in ids if pid not in set(reused)]

    schema = _critique_schema(rubric)
    intro = (
        f"比賽主題：{b['theme'] or '一般攝影比賽'}\n比賽規則：{b['rules'] or '（無）'}\n\n"
        f"評分標準（每項 1～10 分）：\n{_criteria_text(rubric)}\n\n"
        f"以下是通過初選的入圍照片，每張前面都有編號。請逐張評審：\n{CRITIQUE_GUIDE}{retouch.ADJUST_GUIDE}\n"
        "回傳的 id 必須是照片編號。"
    )
    done, total_steps = len(reused), len(ids) + 1
    progress(done, total_steps, f"{who}（{jury.name}）")
    step = jury.batch(FINAL_BATCH)
    for i in range(0, len(todo), step):
        if cancelled():
            return {"cancelled": True}
        batch = todo[i : i + step]
        system = TEACHER_SYSTEM
        if jury.local:  # what the on-device model has learned in seminars, chosen for this photo
            from . import seminar

            system += seminar.guide(ctx, batch[0])
        answers = _answers(jury.ask("finals", system, [intro, *_photo_parts(ctx, batch, jury.px)], schema, photos=len(batch)), batch)
        for pid, ans in answers.items():
            rec, total = _combined(ctx, rubric, ans)
            ctx.db.run(
                "UPDATE contest_scores SET final=?, final_total=?, final_look=? WHERE contest_id=? AND photo_id=?",
                (json.dumps(rec, ensure_ascii=False), total, ctx.look_key(pid), cid, pid),
            )
        done += len(batch)
        progress(done, total_steps, f"{who}（{jury.name}）")

    ranked = ctx.db.all(
        "SELECT photo_id, final, final_total FROM contest_scores WHERE contest_id=? AND final_total IS NOT NULL "
        "ORDER BY final_total DESC, photo_id",
        (cid,),
    )
    if not ranked:
        raise CloudError("評審沒有回傳入圍照片的評分，請再試一次。")

    # Jury round: the strongest few side by side on one sheet. Ranking needs comparison, not a second full upload.
    picks = int(b["sizes"]["picks"])
    top = ranked[: max(JURY_SIZE, picks + 2)]
    summary = {"overall": "", "ranking": [], "provider": jury.name, "engine": engine, "at": time.time(), "reused": len(reused),
               "triaged": len(tri)}  # fmt: skip
    if len(top) >= 2 and not cancelled():
        jschema = {
            "type": "object",
            "properties": {
                "ranking": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {"no": {"type": "integer"}, "why": {"type": "string"}},
                        "required": ["no", "why"],
                        "additionalProperties": False,
                    },
                },
                "overall": {"type": "string"},
            },
            "required": ["ranking", "overall"],
            "additionalProperties": False,
        }
        lines = []
        for n, r in enumerate(top, 1):
            f = json.loads(r["final"])
            lines.append(f"{n}.《{f.get('title') or '未命名'}》個別評分 {r['final_total']:.0f}｜優點：{f.get('strengths', '')}｜可能扣分：{f.get('weaknesses', '')}")
        ask = (
            f"比賽主題：{b['theme'] or '一般攝影比賽'}\n比賽規則：{b['rules'] or '（無）'}\n理想的得獎作品：{rubric['ideal']}\n\n"
            + (f"下面這張總表是分數最高的 {len(top)} 張入圍照片，左上角有編號。每一張你都已經個別看過，評語如下：\n" if not jury.local
               else f"下面是分數最高的 {len(top)} 張入圍照片，每一張你都已經個別看過，評語如下：\n")
            + "\n".join(lines)
        )  # fmt: skip
        try:
            if jury.local:
                # A small model cannot weigh eight pictures on one sheet against each other: the individual scores
                # decide the order, and it writes the advice from its own critiques.
                schema = {"type": "object", "properties": {"overall": {"type": "string"}}, "required": ["overall"], "additionalProperties": False}
                got = jury.ask("jury", TEACHER_SYSTEM, [ask + f"\n\n請寫 overall：給參賽者的總評與投稿建議（建議投哪 {picks} 張、理由、要注意什麼），"
                                                           "200 字以內。提到照片時請用作品名稱。"], schema, max_tokens=900)  # fmt: skip
                summary["overall"] = str(got[0][1].get("overall", ""))[:800] if got else ""
            else:
                sheet = editing.contact_sheet([Image.open(ctx.preview(r["photo_id"], 1024)) for r in top],
                                              list(range(1, len(top) + 1)), cols=4, cell=512)  # fmt: skip
                juser = ask + (
                    "\n\n請把它們放在一起比較，排出名次：\n"
                    "- ranking：由第一名排到最後一名，全部都要列出，no 是總表上的編號，why 用一句話說明它排在這個位置的理由。\n"
                    f"- overall：給參賽者的總評與投稿建議（建議投哪 {picks} 張、理由、要注意什麼），200 字以內。提到照片時請用作品名稱。"
                )
                got = jury.ask("jury", TEACHER_SYSTEM, [juser, Img(imaging.jpeg_bytes(sheet, 88))], jschema, photos=len(top))
                summary["ranking"] = _borda(top, [d.get("ranking", []) for _, d, _ in got])
                summary["overall"] = str(got[0][1].get("overall", ""))[:800] if got else ""
                if len(got) > 1:
                    summary["voters"] = [m["name"] for m, _, _ in got]
        except CloudError as e:
            summary["overall"] = f"（比較排名失敗：{e}。以下名次依個別分數排列。）"
    progress(total_steps, total_steps, "完成")

    order_ids = [it["id"] for it in summary["ranking"]]
    order_ids += [r["photo_id"] for r in ranked if r["photo_id"] not in set(order_ids)]
    ctx.db.many(
        "UPDATE contest_scores SET final_rank=? WHERE contest_id=? AND photo_id=?",
        [(i + 1, cid, pid) for i, pid in enumerate(order_ids)],
    )
    summary["picks"] = order_ids[:picks]
    _save(ctx, cid, summary=summary)
    return summary


def _borda(top, rankings: list[list[dict]]) -> list[dict]:
    """The judges' orders made one: each place is worth points, first most. A photo a judge left out ranks below the ones
    it named, in order of score. The reason shown is from the first judge who gave one."""
    n = len(top)
    points = [0.0] * n
    why: dict[int, str] = {}
    for ranking in rankings:
        order: list[int] = []
        for it in ranking:
            k = it.get("no") if isinstance(it, dict) else None
            if isinstance(k, int) and 1 <= k <= n and k - 1 not in order:
                order.append(k - 1)
                why.setdefault(k - 1, str(it.get("why", ""))[:300])
        order += [i for i in range(n) if i not in order]  # top is already in score order
        for place, i in enumerate(order):
            points[i] += n - place
    if not rankings:
        return []
    best = sorted(range(n), key=lambda i: (-points[i], -top[i]["final_total"], i))
    return [{"id": top[i]["photo_id"], "why": why.get(i, "")} for i in best]


# ------------------------------------------------------------------- results


def state(ctx: Ctx, cid: int) -> dict:
    """Everything the contest screen needs in one object."""
    c = get(ctx, cid)
    n = ctx.db.one(
        "SELECT SUM(local IS NOT NULL) l, SUM(teacher IS NOT NULL) t, SUM(final IS NOT NULL) f, SUM(triage IS NOT NULL) g "
        "FROM contest_scores WHERE contest_id=?",
        (cid,),
    )
    pool = candidate_pool(ctx, c)
    scored = n["l"] or 0
    c.update({
        "scope_photos": scope_count(ctx, c["brief"]),
        "library_photos": ctx.db.val("SELECT COUNT(*) FROM photos WHERE error IS NULL") or 0,
        "pool": len(pool),
        "scored_local": scored, "scored_teacher": n["t"] or 0, "scored_final": n["f"] or 0, "scored_triage": n["g"] or 0,
        "triage_next": 0 if engines(c)["finals"] == "local" else triage_size(c, scored),
        "engines": engines(c),
        "panel": _judges(ctx, "panel"),
        "usage": usage(ctx, cid),
        "image_tokens": estimate_image_tokens(ctx.settings.cloud.image_px),
    })  # fmt: skip
    return c


def results(ctx: Ctx, cid: int, limit: int = 300) -> list[dict]:
    rows = ctx.db.all(
        "SELECT s.*, p.filename, p.path, p.caption, p.category, p.aesthetic, p.tech, p.event_id, p.width, p.height, "
        "(SELECT e.recipe IS NOT NULL FROM edits e WHERE e.photo_id=p.id) edited "
        "FROM contest_scores s JOIN photos p ON p.id=s.photo_id WHERE s.contest_id=? AND s.local_total IS NOT NULL "
        "ORDER BY (s.final_rank IS NULL), s.final_rank, COALESCE(s.calibrated, s.local_total) DESC, s.photo_id LIMIT ?",
        (cid, limit),
    )
    out = []
    for r in rows:
        d = dict(r)
        for k in ("local", "teacher", "final", "triage"):
            d[k] = json.loads(d[k]) if d[k] else None
        # edited since the score shown was given: the score is for an earlier look of the photo
        d["stale"] = (d["final_look" if d["final"] else "local_look"] or "") != ctx.look_key(d["photo_id"])
        out.append(d)
    return out
