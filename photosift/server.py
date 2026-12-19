"""HTTP API and static UI. Bound to localhost only: this is a single-user desktop app."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import (bench, book, cleanup, cloud, config, contest, editing, exhibition, export, faces, gear, grouping, imaging, local_vlm, masters, mentor, notebook, party, pipeline, places, retouch,
               retouch_batch, retouch_seminar, seminar, shootplan, sport, submission, sun, taste, taxonomy, tone, wizard)  # fmt: skip
from .cloud import CloudError
from .context import Ctx
from .db import photo_dict
from .jobs import Busy, JobRunner

WEB = Path(__file__).parent / "web"

LIST_COLS = (
    "p.id, p.filename, p.width, p.height, p.taken_at, p.category, p.aesthetic, p.tech, p.sharp, p.prefilter, "
    "p.vlm_score, p.group_id, p.group_size, p.is_best, p.flags, p.rating, p.flag, p.caption, p.event_id, p.error, "
    "p.light, p.taste, "
    "(SELECT e.recipe IS NOT NULL FROM edits e WHERE e.photo_id=p.id) edited, "
    "(SELECT CAST(e.updated_at AS INTEGER) FROM edits e WHERE e.photo_id=p.id AND e.recipe IS NOT NULL) edit_at"
)
SORTS = {
    "time": "p.taken_ts ASC, p.id",
    "time_desc": "p.taken_ts DESC, p.id DESC",
    # Photos the local model has scored come first: its score and the rough pre-score are different scales.
    "score": "(p.vlm_score IS NULL), COALESCE(p.vlm_score, p.prefilter) DESC, p.id",
    "prefilter": "p.prefilter DESC, p.id",
    "aesthetic": "p.aesthetic DESC, p.id",
    "tech": "p.tech DESC, p.id",
    "rating": "p.rating DESC, p.prefilter DESC, p.id",
    "taste": "(p.taste IS NULL), p.taste DESC, p.prefilter DESC, p.id",
}


class FolderIn(BaseModel):
    path: str


class PhotoPatch(BaseModel):
    rating: int | None = None
    flag: str | None = None  # "pick" | "reject" | "" to clear
    place: str | None = None  # where it was taken, in the photographer's words; "" clears it


class PlacesIn(BaseModel):
    scope: str = "picks"     # picks | all
    limit: int = 0           # groups this time; 0 for all that are waiting
    redo: bool = False


class AnswerIn(BaseModel):
    text: str | None = None  # None or "": keep the model's guess


class KeyIn(BaseModel):
    provider: str
    key: str


class AnalyzeIn(BaseModel):
    annotate_limit: int = 0


class AnnotateIn(BaseModel):
    limit: int = 200
    redo: bool = False
    refresh: bool = False  # also the photos annotated before the notebook said what it says now


class ContestIn(BaseModel):
    name: str
    theme: str = ""
    rules: str = ""
    notes: str = ""
    scope: dict = {}
    sizes: dict = {}
    exclude_flawed: bool = True
    max_per_event: int = 0
    # what the definition wizard learned
    constraints: dict = {}
    profile: dict = {}
    qa: list = []
    examples: dict = {}
    insight: str = ""
    spec: dict = {}

    def extra(self) -> dict:
        return {k: getattr(self, k) for k in contest.BRIEF_EXTRA}


class CoachIn(BaseModel):
    use_cloud: bool = True
    engine: str | None = None  # cloud | local | builtin; when given it decides, and is remembered for the contest


class EnginesIn(BaseModel):
    rubric: str | None = None
    calibrate: str | None = None
    finals: str | None = None


class RubricIn(BaseModel):
    rubric: dict


class ExportIn(BaseModel):
    dest: str
    photo_ids: list[int] = []
    include_raw: bool = True
    top: int | None = None


class RenameIn(BaseModel):
    title: str


class SubmissionIn(BaseModel):
    spec: dict | None = None
    photo_ids: list[int] | None = None


class EntryIn(BaseModel):
    title: str | None = None
    description: str | None = None
    use_edit: bool | None = None
    status: str | None = None
    questions: list | None = None


class CopyIn(BaseModel):
    only_empty: bool = False
    use_cloud: bool = True


class PackageIn(BaseModel):
    kind: str
    dest: str
    zip: bool = False


class RevealIn(BaseModel):
    at: float


class ReviewIn(BaseModel):
    scope: str
    id: int | None = None
    mode: str = "cloud"     # cloud | local | stats


class PairIn(BaseModel):
    better: int
    worse: int


class StatusIn(BaseModel):
    status: str


class PlanIn(BaseModel):
    lat: float
    lon: float
    place: str = ""
    day: str
    genre: str
    subject: str = ""
    camera: str = ""
    lens: str = ""
    use_model: bool = True


class DestIn(BaseModel):
    dest: str


class ExhibitionIn(BaseModel):
    name: str | None = None
    spec: dict | None = None


class ThemeIn(BaseModel):
    key: str | None = None
    text: str | None = None
    seeds: list[int] | None = None


class PoolIn(BaseModel):
    excluded: list[int] | None = None
    pinned: list[int] | None = None


class ModeIn(BaseModel):
    mode: str = "cloud"


class WorkIn(BaseModel):
    layout: str | None = None
    title: str | None = None
    description: str | None = None
    use_edit: bool | None = None
    questions: list | None = None


class MoveIn(BaseModel):
    by: int = 0
    swap_with: int | None = None
    role: str | None = None


class LevelIn(BaseModel):
    photo_ids: list[int] | None = None  # None: every work that leans


class ProfileIn(BaseModel):
    questions: list | None = None
    bio: str | None = None
    statement: str | None = None


class HandInIn(BaseModel):
    dest: str
    zip: bool = False


class SeminarIn(BaseModel):
    photo_ids: list[int] | None = None
    n: int = seminar.DEFAULT_PHOTOS


class ThemesIn(BaseModel):
    source: str = "picks"


class FindIn(BaseModel):
    themes: list[dict]
    per_theme: int = 3
    commons: bool = True
    web: bool = True


class StudyIn(BaseModel):
    ids: list[int] | None = None
    n: int = masters.STUDY_DEFAULT


class BenchIn(BaseModel):
    models: list[str] = []
    photo_ids: list[int] | None = None
    n: int = bench.PHOTOS
    roles: list[str] = ["annotate", "judge", "retouch"]


class BenchApply(BaseModel):
    annotator: str | None = None
    judge: str | None = None
    notebooks: bool = False  # also switch to the notebooks written for the judging model, where it has them


class TemplateIn(BaseModel):
    name: str = ""
    photo_ids: list[int] = []
    note: str = ""


class TemplatePatch(BaseModel):
    name: str | None = None
    note: str | None = None


class ToneIn(BaseModel):
    photo_id: int
    key: str = ""
    keys: list[str] = []
    strength: float = 0.8
    mode: str = "style"       # style: learn the look | copy: the template photo's own adjustments
    correct: bool = True      # correct the photo's own light first
    current: dict | None = None  # the edit as it stands in the editor, saved or not
    use_model: bool = True


class ToneBatchIn(BaseModel):
    key: str
    scope: str = "picks"      # picks | all | exhibition
    exhibition_id: int | None = None
    strength: float = 0.8
    mode: str = "style"
    correct: bool = True


class GearIn(BaseModel):
    cameras: list[str] | None = None  # None: the two bodies used most
    notes: str = ""
    mode: str = "cloud"               # cloud | local


class BatchIn(BaseModel):
    limit: int = retouch_batch.DEFAULT
    scope: str = "picks"   # picks | all
    edges: bool = False    # also ask about clutter at the edges, which may bring a crop
    rounds: int = 1        # how many times the model checks its own result


class DecideIn(BaseModel):
    ids: list[int]
    action: str            # accept | reject | revert


class PartyIn(BaseModel):
    name: str | None = None
    events: list[int] | None = None
    spec: dict | None = None


class PrepareIn(BaseModel):
    faces: bool = True     # find and group faces on this computer
    look: bool = True      # the on-device model reads each photo
    redo: bool = False     # read again photos read before


class MineIn(BaseModel):
    mine: str | None = None  # keep | drop | None: back to the program's choice


class TitleIn(BaseModel):
    title: str


class PersonIn(BaseModel):
    name: str | None = None
    hidden: bool | None = None
    into: int | None = None  # merge this person into another


class PartyDecideIn(BaseModel):
    action: str            # accept | reject


class BurstIn(BaseModel):
    photo_id: int
    action: str            # pick: this frame instead | none: nothing from this burst | reset: the program's choice


class CleanSelIn(BaseModel):
    ids: list[int]
    sel: bool | None = None  # tick, untick, or back to the program's choice


class CheckIn(BaseModel):
    everything: bool = False  # also every photo not looked at yet, for composition


class AdoptIn(BaseModel):
    photo_id: int
    version: str


class RulesIn(BaseModel):
    rules: list  # each a sentence, or {id, text, when, when_en, pin} as the notebook holds them


class WizardIn(BaseModel):
    draft: dict = {}
    text: str = ""
    round: int = 1
    labels: dict[str, str] = {}


class RecipeIn(BaseModel):
    recipe: dict = {}


class SuggestIn(BaseModel):
    rounds: int = 1
    contest_id: int | None = None


def create_app(ctx: Ctx | None = None) -> FastAPI:
    ctx = ctx or Ctx()
    jobs = JobRunner()
    app = FastAPI(title="PhotoSift", docs_url=None, redoc_url=None)
    app.state.ctx, app.state.jobs, app.state.window = ctx, jobs, None
    local_cache = {"t": 0.0, "v": None}

    @app.middleware("http")
    async def same_origin(request: Request, call_next):
        # A web page open in the user's browser must not be able to drive this local API.
        origin = request.headers.get("origin")
        if origin and request.method not in ("GET", "HEAD", "OPTIONS"):
            host = request.headers.get("host", "")
            if origin.split("://", 1)[-1] != host:
                return JSONResponse({"detail": "cross-origin request refused"}, status_code=403)
        return await call_next(request)

    @app.exception_handler(CloudError)
    async def cloud_error(_, e: CloudError):
        return JSONResponse({"detail": str(e)}, status_code=502)

    @app.exception_handler(local_vlm.LocalModelError)
    async def local_error(_, e):
        return JSONResponse({"detail": str(e)}, status_code=502)

    @app.exception_handler(Busy)
    async def busy(_, e: Busy):
        return JSONResponse({"detail": str(e)}, status_code=409)

    def local_status(force: bool = False) -> dict:
        if force or time.time() - local_cache["t"] > 8:
            st = local_vlm.LocalVLM(ctx.settings.local).status()
            judge = ctx.settings.local.judge_model
            st["judge"] = judge or st.get("model", "")
            st["judge_ok"] = (not judge) or any(m["name"] == judge for m in st["models"])
            ram = local_vlm.system_ram_gb()
            st["ram_gb"] = round(ram)
            st["recommended"] = local_vlm.recommend_models(ram)
            local_cache.update(t=time.time(), v=st)
        return local_cache["v"]

    # ------------------------------------------------------------- overview

    @app.get("/api/status")
    def status():
        db = ctx.db
        c = db.one(
            "SELECT COUNT(*) n, SUM(error IS NOT NULL) bad, SUM(vlm IS NOT NULL) annotated, "
            "SUM(is_best=0) dup, SUM(flags != '[]') flawed, SUM(flag='pick') picks, SUM(flag='reject') rejects, "
            "SUM(prefilter IS NOT NULL) analysed, SUM(taste IS NOT NULL) tasted, "
            f"SUM(vlm IS NOT NULL AND vlm NOT LIKE '%\"v\": {local_vlm.ANNOTATION_V}%') outdated FROM photos"
        )
        prov = ctx.settings.cloud.provider
        cli = cloud.via_cli(ctx.settings, prov)
        return {
            "photos": c["n"] or 0, "unreadable": c["bad"] or 0, "analysed": c["analysed"] or 0,
            "annotated": c["annotated"] or 0, "duplicates": c["dup"] or 0, "flawed": c["flawed"] or 0,
            "picks": c["picks"] or 0, "rejects": c["rejects"] or 0,
            "taste_ready": bool(c["tasted"]), "annotations_outdated": c["outdated"] or 0,
            "embedded": db.val("SELECT COUNT(*) FROM embeddings") or 0,
            "events": db.val("SELECT COUNT(*) FROM events") or 0,
            "folders": db.val("SELECT COUNT(*) FROM folders") or 0,
            "job": jobs.snapshot(),
            "local": local_status(),
            "cloud": {"provider": prov, "label": cloud.LABELS[prov], "via": "cli" if cli else "api",
                      "model": cloud.spec_of(ctx.settings, {"provider": prov})["model"],
                      "has_key": _has_key(prov)},
            "native_dialog": app.state.window is not None,
            "home": str(ctx.home),
        }  # fmt: skip

    def _has_key(provider: str) -> bool:
        """Whether the chosen way of reaching this provider is set up: a key, or the command-line tool."""
        return cloud.ready(ctx.settings, cloud.spec_of(ctx.settings, {"provider": provider}))

    @app.get("/api/job")
    def job():
        return {"job": jobs.snapshot()}

    @app.post("/api/job/cancel")
    def job_cancel():
        return {"cancelled": jobs.cancel()}

    # -------------------------------------------------------------- folders

    @app.get("/api/folders")
    def folders():
        rows = ctx.db.all(
            "SELECT f.id, f.path, f.last_scan, COUNT(p.id) photos FROM folders f LEFT JOIN photos p ON p.folder_id=f.id "
            "GROUP BY f.id ORDER BY f.id"
        )
        return [dict(r) | {"exists": Path(r["path"]).is_dir()} for r in rows]

    @app.post("/api/folders")
    def add_folder(body: FolderIn):
        p = Path(body.path).expanduser()
        if not p.is_dir():
            raise HTTPException(400, f"找不到資料夾：{body.path}")
        p = p.resolve()
        for r in ctx.db.all("SELECT path FROM folders"):
            q = Path(r["path"])
            if p == q or q in p.parents:
                raise HTTPException(400, f"這個資料夾已經包含在「{q}」裡了。")
            if p in q.parents:
                raise HTTPException(400, f"已加入的「{q}」在這個資料夾裡面。請先移除它，再加入上層資料夾。")
        cur = ctx.db.run("INSERT INTO folders(path, added_at) VALUES (?,?)", (str(p), time.time()))
        return {"id": cur.lastrowid, "path": str(p)}

    @app.delete("/api/folders/{fid}")
    def remove_folder(fid: int):
        """Forgets the folder and its analysis. The photos on disk are not touched."""
        ids = [r[0] for r in ctx.db.all("SELECT id FROM photos WHERE folder_id=?", (fid,))]
        ctx.db.run("DELETE FROM folders WHERE id=?", (fid,))
        for pid in ids:
            ctx.drop_cached(pid)
        ctx.bump()
        if ctx.db.val("SELECT COUNT(*) FROM photos"):
            grouping.rebuild_events(ctx)
        else:
            ctx.db.run("DELETE FROM events")
        return {"removed": len(ids)}

    @app.post("/api/pick-folder")
    def pick_folder():
        w = app.state.window
        if w is None:
            return {"supported": False}
        import webview

        # pywebview 6 renamed the constant; older versions only have FOLDER_DIALOG.
        kind = webview.FileDialog.FOLDER if hasattr(webview, "FileDialog") else webview.FOLDER_DIALOG
        res = w.create_file_dialog(kind)
        return {"supported": True, "path": res[0] if res else None}

    @app.get("/api/browse")
    def browse(path: str = ""):
        """Sub-folders of a directory, for the folder chooser when there is no native dialog."""
        p = Path(path).expanduser() if path else Path.home()
        if not p.is_dir():
            raise HTTPException(400, "找不到這個資料夾。")
        p = p.resolve()
        try:
            dirs = sorted((d.name for d in p.iterdir() if d.is_dir() and not d.name.startswith(".")), key=str.lower)
        except PermissionError:
            dirs = []
        return {"path": str(p), "parent": str(p.parent) if p.parent != p else None, "dirs": dirs}

    # ----------------------------------------------------------------- jobs

    @app.post("/api/analyze")
    def analyze(body: AnalyzeIn):
        if not ctx.db.val("SELECT COUNT(*) FROM folders"):
            raise HTTPException(400, "請先加入至少一個相片資料夾。")
        j = jobs.submit("analyze", "分析相片庫", lambda job: pipeline.analyze(ctx, job, body.annotate_limit))
        return j.to_dict()

    @app.get("/api/annotate/plan")
    def annotate_plan():
        """How many photos are waiting, and how many were annotated before the notebook said what it says now."""
        return pipeline.annotation_plan(ctx)

    @app.post("/api/annotate")
    def annotate(body: AnnotateIn):
        def run(job):
            job.stage = "地端模型標註"
            return pipeline.annotate(ctx, job, body.limit, body.redo, body.refresh)

        return jobs.submit("annotate", "地端模型標註", run).to_dict()

    @app.post("/api/regroup")
    def regroup():
        def run(job):
            job.stage = "重新分組"
            out = grouping.rebuild(ctx, job.progress)
            ctx.bump()
            return out

        return jobs.submit("regroup", "重新分組與分類", run).to_dict()

    # --------------------------------------------------------------- photos

    def _filters(q: dict) -> tuple[str, list]:
        where, params = ["1=1"], []
        for key, col in (("folder", "p.folder_id"), ("event", "p.event_id"), ("category", "p.category"), ("group", "p.group_id")):
            if q.get(key) not in (None, ""):
                where.append(f"{col}=?")
                params.append(q[key])
        if q.get("best") == "1":
            where.append("p.is_best=1")
        if q.get("edited") == "1":
            where.append("EXISTS (SELECT 1 FROM edits e WHERE e.photo_id=p.id AND e.recipe IS NOT NULL)")
        if q.get("flag") in ("pick", "reject"):
            where.append("p.flag=?")
            params.append(q["flag"])
        elif q.get("flag") == "none":
            where.append("p.flag IS NULL")
        if q.get("hide_rejects") == "1":
            where.append("COALESCE(p.flag,'') != 'reject'")
        if q.get("quality") == "ok":
            where.append("p.flags='[]' AND p.error IS NULL")
        elif q.get("quality") == "flawed":
            where.append("(p.flags!='[]' OR p.error IS NOT NULL)")
        elif q.get("quality") in ("blurry", "overexposed", "underexposed", "low_contrast"):
            where.append("p.flags LIKE ?")
            params.append(f'%"{q["quality"]}"%')
        if q.get("dups") == "1":
            where.append("p.group_size>1")
        if q.get("min_rating"):
            where.append("p.rating>=?")
            params.append(int(q["min_rating"]))
        if q.get("annotated") == "1":
            where.append("p.vlm IS NOT NULL")
        if q.get("light") in ("night", "blue", "golden", "day"):
            where.append("p.light=?")
            params.append(q["light"])
        return " AND ".join(where), params

    def _search(q: str, limit: int = 240) -> list[tuple[int, float]]:
        """Meaning first (text-image similarity), with literal caption/tag/file-name hits pulled to the front."""
        scores: dict[int, float] = {}
        if ctx.db.val("SELECT COUNT(*) FROM embeddings"):
            emb, ids, vecs = ctx.vectors()
            if len(ids):
                sims = vecs @ emb.texts([q])[0]
                prob = emb.match_prob(sims)
                if prob is not None:
                    # Calibrated model: drop everything when nothing really matches ("a dog" in a
                    # library with no dogs), else keep what is within reach of the best match.
                    keep = prob >= max(1.5e-4, float(prob.max()) / 300.0)
                else:
                    keep = sims >= max(float(np.quantile(sims, 0.80)), float(sims.max()) - 0.06)
                for i in np.argsort(-sims)[:limit]:
                    if keep[i]:
                        scores[int(ids[i])] = float(sims[i])
        like = f"%{q}%"
        # Literal matches also cover what the local model recorded: subject, lighting, composition, mood.
        for r in ctx.db.all("SELECT id FROM photos WHERE caption LIKE ? OR vlm LIKE ? OR filename LIKE ? OR place_desc LIKE ? LIMIT 400", (like, like, like, like)):
            scores[r["id"]] = scores.get(r["id"], 0.0) + 1.0
        return sorted(scores.items(), key=lambda kv: -kv[1])[:limit]

    @app.get("/api/photos")
    def photos(request: Request, offset: int = 0, limit: int = 120, sort: str = "time_desc", q: str = ""):
        params_in = dict(request.query_params)
        where, params = _filters(params_in)
        if sort == "taste":
            taste.update_library(ctx)  # picks and rejects may have changed since the last look
        if q.strip():
            hits = _search(q.strip())
            if not hits:
                return {"total": 0, "items": [], "search": True}
            order = {pid: i for i, (pid, _) in enumerate(hits)}
            rows = ctx.db.all(
                f"SELECT {LIST_COLS} FROM photos p WHERE {where} AND p.id IN ({','.join('?' * len(order))})",
                (*params, *order),
            )
            rows.sort(key=lambda r: order[r["id"]])
            return {"total": len(rows), "items": [photo_dict(r) for r in rows[offset : offset + limit]], "search": True}
        total = ctx.db.val(f"SELECT COUNT(*) FROM photos p WHERE {where}", params)
        rows = ctx.db.all(
            f"SELECT {LIST_COLS} FROM photos p WHERE {where} ORDER BY {SORTS.get(sort, SORTS['time_desc'])} LIMIT ? OFFSET ?",
            (*params, min(limit, 500), offset),
        )
        return {"total": total, "items": [photo_dict(r) for r in rows]}

    @app.get("/api/photos/{pid}")
    def photo(pid: int):
        r = ctx.db.one("SELECT * FROM photos WHERE id=?", (pid,))
        if r is None:
            raise HTTPException(404, "找不到這張照片")
        d = photo_dict(r, full=True)
        d["category_label"] = taxonomy.LABELS.get(d["category"], d["category"])
        if d["event_id"]:
            ev = ctx.db.one("SELECT title FROM events WHERE id=?", (d["event_id"],))
            d["event_title"] = ev["title"] if ev else None
        d["group"] = []
        if d["group_size"] and d["group_size"] > 1:
            d["group"] = [dict(x) for x in ctx.db.all(
                "SELECT id, is_best, sharp, prefilter, flags FROM photos WHERE group_id=? ORDER BY is_best DESC, prefilter DESC",
                (d["group_id"],))]  # fmt: skip
        d["contests"] = []
        for s in ctx.db.all(
            "SELECT s.*, c.name FROM contest_scores s JOIN contests c ON c.id=s.contest_id WHERE s.photo_id=? ORDER BY c.id DESC",
            (pid,),
        ):
            x = dict(s)
            for k in ("local", "teacher", "final"):
                x[k] = json.loads(x[k]) if x[k] else None
            d["contests"].append(x)
        return d

    @app.patch("/api/photos/{pid}")
    def patch_photo(pid: int, body: PhotoPatch):
        if body.rating is not None:
            ctx.db.run("UPDATE photos SET rating=? WHERE id=?", (max(0, min(5, body.rating)), pid))
        if body.flag is not None:
            if body.flag not in ("pick", "reject", ""):
                raise HTTPException(400, "flag 只能是 pick、reject 或空字串")
            ctx.db.run("UPDATE photos SET flag=? WHERE id=?", (body.flag or None, pid))
        if body.place is not None:
            places.set_place(ctx, pid, body.place)
        return dict(ctx.db.one("SELECT id, rating, flag, place_desc, place_by FROM photos WHERE id=?", (pid,)))

    @app.get("/api/places")
    def places_state(scope: str = "picks"):
        return {"plan": places.plan(ctx, "all" if scope == "all" else "picks"), "questions": places.questions(ctx), "recent": places.recent(ctx)}

    @app.post("/api/places/describe")
    def places_describe(body: PlacesIn):
        def run(job):
            job.stage = "判斷拍攝地點"
            return places.describe(ctx, job, "all" if body.scope == "all" else "picks", max(0, body.limit), body.redo)

        return jobs.submit("places", "判斷拍攝地點", run).to_dict()

    @app.post("/api/places/questions/{qid}")
    def places_answer(qid: int, body: AnswerIn):
        try:
            return places.answer(ctx, qid, body.text)
        except KeyError:
            raise HTTPException(404, "找不到這個問題")

    @app.post("/api/groups/{gid}/best/{pid}")
    def set_best(gid: int, pid: int):
        """The user overrides which frame of a burst is kept."""
        if not ctx.db.one("SELECT 1 FROM photos WHERE id=? AND group_id=?", (pid, gid)):
            raise HTTPException(404, "這張照片不在這個群組裡")
        with ctx.db.tx() as c:
            c.execute("UPDATE photos SET is_best=0 WHERE group_id=?", (gid,))
            c.execute("UPDATE photos SET is_best=1 WHERE id=?", (pid,))
        return {"ok": True}

    def _picture(request: Request, path: Path, tag: str):
        """A photo the browser may keep, but must ask about each time: an edit changes it under the same address."""
        etag = f'"{tag}"'
        headers = {"ETag": etag, "Cache-Control": "private, no-cache"}
        if request.headers.get("if-none-match") == etag:
            return Response(status_code=304, headers=headers)
        return FileResponse(path, media_type="image/jpeg", headers=headers)

    @app.get("/api/thumb/{pid}")
    def thumb(pid: int, request: Request, original: bool = False):
        """The photo as it looks now, with its saved edit; `original` asks for the untouched one."""
        p = ctx.thumb_path(pid) if original else ctx.look_thumb(pid)
        if not p.exists():
            raise HTTPException(404)
        return _picture(request, p, f"t{pid}-{'' if original else ctx.look_key(pid)}")

    @app.get("/api/preview/{pid}")
    def preview(pid: int, request: Request, px: int = 1600, original: bool = False):
        px = 2400 if px > 2000 else 1600 if px > 1024 else 1024
        tag = f"p{pid}-{px}-{'' if original else ctx.look_key(pid)}"
        try:
            p = ctx.preview(pid, px) if original else ctx.look(pid, px)
        except KeyError:
            raise HTTPException(404)
        except Exception:
            p, tag = ctx.thumb_path(pid), f"p{pid}-small"  # original moved or unreadable: the thumbnail is better than nothing
            if not p.exists():
                raise HTTPException(404)
        return _picture(request, p, tag)

    def _show_in_file_manager(path: str) -> None:
        """Highlights a file, or opens a folder, in Finder / Explorer."""
        folder = Path(path).is_dir()
        try:
            if sys.platform == "darwin":
                subprocess.Popen(["open", path] if folder else ["open", "-R", path])
            elif sys.platform == "win32":
                subprocess.Popen(["explorer", os.path.normpath(path)] if folder else ["explorer", "/select,", os.path.normpath(path)])
            else:
                subprocess.Popen(["xdg-open", path if folder else str(Path(path).parent)])
        except OSError:
            raise HTTPException(500, f"無法開啟檔案管理員。位置：{path}")

    @app.post("/api/reveal/{pid}")
    def reveal(pid: int):
        r = ctx.db.one("SELECT path FROM photos WHERE id=?", (pid,))
        if r is None or not Path(r["path"]).exists():
            raise HTTPException(404, "原始檔已不在原本的位置")
        _show_in_file_manager(r["path"])
        return {"ok": True}

    # ---------------------------------------------------------------- editing

    def _photo_or_404(pid: int) -> None:
        if not ctx.db.one("SELECT 1 FROM photos WHERE id=? AND error IS NULL", (pid,)):
            raise HTTPException(404, "找不到這張照片")

    @app.get("/api/edit/{pid}")
    def get_edit(pid: int):
        _photo_or_404(pid)
        d = retouch.load(ctx, pid)
        try:
            d["stats"] = retouch.photo_stats(ctx, pid, retouch.base_image(ctx, pid))
        except OSError:
            raise HTTPException(404, "原始檔已不在原本的位置，無法修圖")
        return d

    @app.put("/api/edit/{pid}")
    def put_edit(pid: int, body: RecipeIn):
        """Saves the edit as a recipe. The original file is not touched."""
        _photo_or_404(pid)
        return {"recipe": retouch.save_recipe(ctx, pid, body.recipe)}

    @app.get("/api/edit/{pid}/render")
    def render_edit(pid: int, r: str = "{}", px: int = 1024):
        """Live preview of any recipe, saved or not."""
        _photo_or_404(pid)
        try:
            recipe = retouch.load(ctx, pid)["recipe"] or {} if r == "saved" else json.loads(r)
        except json.JSONDecodeError:
            raise HTTPException(400, "調整參數格式不正確")
        try:
            base = retouch.base_image(ctx, pid, 1600 if px > 1024 else 1024)
        except OSError:
            raise HTTPException(404, "原始檔已不在原本的位置")
        out = editing.render(base, recipe if isinstance(recipe, dict) else {})
        if 64 <= px < 1024:  # a small one, for lists of before and after
            out = imaging.resized(out, px)
        return Response(imaging.jpeg_bytes(out, 88), media_type="image/jpeg", headers={"Cache-Control": "no-store"})

    @app.post("/api/edit/{pid}/suggest")
    def suggest_edit(pid: int, body: SuggestIn):
        """On-device suggestion, with the model checking its own result. No tokens."""
        _photo_or_404(pid)
        return retouch.suggest_local(ctx, pid, max(0, min(body.rounds, 2)), body.contest_id)

    @app.post("/api/edit/{pid}/review")
    def review_edit(pid: int, body: RecipeIn):
        """One external-model review of a before/after pair. Uploads one small composite image."""
        _photo_or_404(pid)
        if editing.is_identity(body.recipe):
            raise HTTPException(400, "還沒有做任何調整。")
        return retouch.review_cloud(ctx, pid, body.recipe)

    @app.post("/api/edit/export")
    def export_edits(body: ExportIn):
        if not body.photo_ids:
            raise HTTPException(400, "沒有選取照片")
        return export.export_edited(ctx, body.photo_ids, body.dest)

    # ---------------------------------------------- events, categories, groups

    @app.get("/api/events")
    def events():
        return [dict(r) for r in ctx.db.all("SELECT * FROM events ORDER BY (start_ts IS NULL), start_ts DESC")]

    @app.patch("/api/events/{eid}")
    def rename_event(eid: int, body: RenameIn):
        t = body.title.strip()
        if not t:
            raise HTTPException(400, "名稱不能是空的")
        ctx.db.run("UPDATE events SET title=?, user_title=1 WHERE id=?", (t[:80], eid))
        return {"ok": True}

    @app.get("/api/categories")
    def categories():
        rows = ctx.db.all(
            "SELECT category, COUNT(*) n, (SELECT id FROM photos q WHERE q.category=p.category ORDER BY q.is_best DESC, COALESCE(q.vlm_score, q.prefilter) DESC LIMIT 1) cover "
            "FROM photos p WHERE category IS NOT NULL GROUP BY category ORDER BY n DESC"
        )
        return [{"key": r["category"], "label": taxonomy.LABELS.get(r["category"], r["category"]), "count": r["n"], "cover": r["cover"]} for r in rows]

    @app.get("/api/groups")
    def groups(offset: int = 0, limit: int = 40):
        total = ctx.db.val("SELECT COUNT(DISTINCT group_id) FROM photos WHERE group_size>1")
        gids = [r[0] for r in ctx.db.all(
            "SELECT group_id FROM photos WHERE group_size>1 GROUP BY group_id ORDER BY MIN(taken_ts) DESC LIMIT ? OFFSET ?",
            (limit, offset))]  # fmt: skip
        out = []
        for gid in gids:
            members = ctx.db.all(
                f"SELECT {LIST_COLS} FROM photos p WHERE p.group_id=? ORDER BY p.is_best DESC, p.prefilter DESC", (gid,))  # fmt: skip
            out.append({"id": gid, "photos": [photo_dict(m) for m in members]})
        return {"total": total, "groups": out}

    # ---------------------------------------------------------------- clearing out

    @app.get("/api/cleanup")
    def cleanup_state():
        return cleanup.state(ctx)

    @app.post("/api/cleanup/scan")
    def cleanup_scan():
        return jobs.submit("cleanup_scan", "找明顯有問題的照片", lambda job: cleanup.scan(ctx, job.progress)).to_dict()

    @app.post("/api/cleanup/check")
    def cleanup_check(body: CheckIn):
        """The on-device model looks at the doubtful photos. Nothing leaves the computer."""
        def run(job):
            job.stage = "地端模型看可疑的照片"
            return cleanup.check(ctx, job.progress, job.cancelled, body.everything)

        return jobs.submit("cleanup_check", "地端模型看可疑的照片", run).to_dict()

    @app.post("/api/cleanup/select")
    def cleanup_select(body: CleanSelIn):
        cleanup.decide(ctx, body.ids, body.sel)
        return cleanup.state(ctx)

    @app.post("/api/cleanup/trash")
    def cleanup_trash():
        """The ticked originals go to the system Trash, where they can be put back until it is emptied."""
        return jobs.submit("cleanup_trash", "把問題照片移到垃圾桶", lambda job: cleanup.trash(ctx, job.progress)).to_dict()

    @app.get("/api/facets")
    def facets():
        """Counts for the filter controls."""
        flaw = {}
        for k in ("blurry", "overexposed", "underexposed", "low_contrast"):
            flaw[k] = ctx.db.val("SELECT COUNT(*) FROM photos WHERE flags LIKE ?", (f'%"{k}"%',))
        lights = {r["light"]: r["n"] for r in ctx.db.all("SELECT light, COUNT(*) n FROM photos WHERE light IS NOT NULL GROUP BY light")}
        return {
            "folders": folders(),
            "events": [{"id": e["id"], "title": e["title"], "count": e["count"]} for e in events()],
            "categories": categories(),
            "flaws": flaw,
            "lights": [{"key": k, "label": sun.LABELS[k], "count": lights[k]} for k in ("golden", "blue", "night", "day") if k in lights],
        }

    # -------------------------------------------------------------- contests

    @app.get("/api/contests")
    def contests():
        return [
            {"id": r["id"], "name": r["name"], "created_at": r["created_at"], "has_rubric": r["rubric"] is not None,
             "done": r["summary"] is not None}
            for r in ctx.db.all("SELECT * FROM contests ORDER BY id DESC")
        ]  # fmt: skip

    @app.post("/api/contests")
    def new_contest(body: ContestIn):
        cid = contest.create(ctx, body.name, body.theme, body.rules, body.notes, body.scope, body.sizes,
                             body.exclude_flawed, body.max_per_event, body.extra())  # fmt: skip
        return contest.state(ctx, cid)

    def _contest(cid: int) -> dict:
        try:
            return contest.state(ctx, cid)
        except KeyError:
            raise HTTPException(404, "找不到這個比賽")

    @app.get("/api/contests/{cid}")
    def get_contest(cid: int):
        return _contest(cid)

    @app.put("/api/contests/{cid}")
    def update_contest(cid: int, body: ContestIn):
        c = _contest(cid)
        brief = {
            "theme": body.theme.strip(), "rules": body.rules.strip(), "notes": body.notes.strip(), "scope": body.scope,
            "sizes": {**contest.DEFAULT_SIZES, **body.sizes}, "exclude_flawed": body.exclude_flawed,
            "max_per_event": body.max_per_event, "engines": c["brief"].get("engines"),
            # an edit from the plain form leaves the wizard's findings in place unless it sends new ones
            **{k: (v or c["brief"].get(k)) for k, v in body.extra().items() if v or c["brief"].get(k)},
        }  # fmt: skip
        ctx.db.run("UPDATE contests SET name=?, brief=? WHERE id=?", (body.name.strip() or c["name"], json.dumps(brief, ensure_ascii=False), cid))
        return _contest(cid)

    @app.delete("/api/contests/{cid}")
    def delete_contest(cid: int):
        ctx.db.run("DELETE FROM contests WHERE id=?", (cid,))
        return {"ok": True}

    @app.post("/api/contests/{cid}/coach")
    def coach(cid: int, body: CoachIn):
        _contest(cid)
        try:
            if body.engine:
                contest.set_engines(ctx, cid, {"rubric": body.engine})
            contest.coach(ctx, cid, body.use_cloud, body.engine)
        except ValueError as e:
            raise HTTPException(400, str(e))
        except local_vlm.LocalModelError as e:
            raise HTTPException(502, f"地端模型沒有寫出評分標準：{e}")
        return _contest(cid)

    @app.put("/api/contests/{cid}/engines")
    def contest_engines(cid: int, body: EnginesIn):
        """Who does each step of this contest: the on-device model, one external model, or the panel."""
        _contest(cid)
        try:
            contest.set_engines(ctx, cid, {k: v for k, v in body.model_dump().items() if v})
        except ValueError as e:
            raise HTTPException(400, f"不支援的評審方式：{e}")
        return _contest(cid)

    @app.put("/api/contests/{cid}/rubric")
    def edit_rubric(cid: int, body: RubricIn):
        """The user's own edits to the rubric. Scores made with the old one are discarded."""
        _contest(cid)
        try:
            rubric = contest.normalise_rubric(body.rubric, "edited")
        except CloudError:
            raise HTTPException(400, "評分標準至少要有兩項。")
        rubric["id"] = f"edit{int(time.time())}"
        with ctx.db.tx() as c:
            c.execute("DELETE FROM contest_scores WHERE contest_id=?", (cid,))
            c.execute("UPDATE contests SET rubric=?, calibration=NULL, summary=NULL WHERE id=?",
                      (json.dumps(rubric, ensure_ascii=False), cid))  # fmt: skip
        return _contest(cid)

    @app.post("/api/contests/{cid}/local")
    def contest_local(cid: int, rescore: bool = False):
        _contest(cid)

        def run(job):
            job.stage = "地端評審"
            return contest.score_local(ctx, cid, job.progress, job.cancelled, rescore)

        return jobs.submit("contest_local", "地端評審", run).to_dict()

    @app.get("/api/contests/{cid}/outgoing/{step}")
    def outgoing(cid: int, step: str):
        """Exactly which photos the next external step would upload, so the user can look before agreeing."""
        _contest(cid)
        try:
            out = contest.outgoing(ctx, cid, step)
        except KeyError:
            raise HTTPException(404)
        prov = ctx.settings.cloud.provider
        cli = cloud.via_cli(ctx.settings, prov)
        model = cloud.spec_of(ctx.settings, {"provider": prov})["model"]
        return {**out, "image_px": ctx.settings.cloud.image_px, "via": "cli" if cli else "api",
                "provider": cloud.LABELS[prov], "model": model or ("工具的預設模型" if cli else "")}  # fmt: skip

    @app.post("/api/contests/{cid}/calibrate")
    def contest_calibrate(cid: int):
        _contest(cid)

        if contest.engines(contest.get(ctx, cid))["calibrate"] == "skip":
            raise HTTPException(400, "這場比賽設定成不校準。")

        def run(job):
            job.stage = "外部評審校準"
            return contest.calibrate(ctx, cid, job.progress, job.cancelled)

        return jobs.submit("contest_calibrate", "外部評審校準", run).to_dict()

    @app.post("/api/contests/{cid}/finals")
    def contest_finals(cid: int):
        _contest(cid)

        title = "地端決選" if contest.engines(contest.get(ctx, cid))["finals"] == "local" else "外部評審決選"

        def run(job):
            job.stage = title
            return contest.finals(ctx, cid, job.progress, job.cancelled)

        return jobs.submit("contest_finals", title, run).to_dict()

    @app.get("/api/contests/{cid}/results")
    def contest_results(cid: int):
        _contest(cid)
        return contest.results(ctx, cid)

    @app.post("/api/contests/{cid}/export")
    def contest_export(cid: int, body: ExportIn):
        _contest(cid)
        return export.export_contest(ctx, cid, body.dest, body.top, body.include_raw)

    @app.post("/api/export")
    def export_photos(body: ExportIn):
        if not body.photo_ids:
            raise HTTPException(400, "沒有選取照片")
        return export.copy_photos(ctx, body.photo_ids, body.dest, body.include_raw)

    # ----------------------------------------------------------- submission

    @app.get("/api/contests/{cid}/submission")
    def get_submission(cid: int, seed: int = 1):
        """seed=0 only looks; otherwise the first visit starts the list from the jury's picks."""
        _contest(cid)
        return submission.state(ctx, cid, bool(seed))

    @app.post("/api/contests/{cid}/submission/reveal")
    def reveal_package(cid: int, body: RevealIn):
        """Opens a package built earlier. Only folders this contest's own log recorded can be opened."""
        _contest(cid)
        folder = submission.package_folder(ctx, cid, body.at)
        if folder is None:
            raise HTTPException(404, "這個資料夾已經不在原本的位置")
        _show_in_file_manager(str(folder))
        return {"ok": True}

    @app.put("/api/contests/{cid}/submission")
    def put_submission(cid: int, body: SubmissionIn):
        _contest(cid)
        if body.photo_ids is not None:
            submission.set_entries(ctx, cid, body.photo_ids)
        if body.spec is not None:
            submission.set_spec(ctx, cid, body.spec)
        return submission.state(ctx, cid)

    @app.patch("/api/contests/{cid}/submission/{pid}")
    def patch_entry(cid: int, pid: int, body: EntryIn):
        _contest(cid)
        submission.update_entry(ctx, cid, pid, body.model_dump(exclude_none=True))
        return submission.state(ctx, cid)

    @app.post("/api/contests/{cid}/submission/{pid}/questions")
    def entry_questions(cid: int, pid: int):
        """The on-device model looks at the photo and asks what only the photographer knows."""
        _contest(cid)
        return {"questions": submission.ask_background(ctx, cid, pid)}

    @app.post("/api/contests/{cid}/submission/copy")
    def entry_copy(cid: int, body: CopyIn):
        """Drafts the descriptions from text alone. No photo is uploaded."""
        _contest(cid)
        out = submission.write_copy(ctx, cid, body.only_empty, body.use_cloud)
        return {**out, **submission.state(ctx, cid)}

    @app.post("/api/contests/{cid}/submission/package")
    def entry_package(cid: int, body: PackageIn):
        _contest(cid)
        if body.kind not in ("prelim", "full"):
            raise HTTPException(400, "不支援的打包方式")

        def run(job):
            job.stage = "製作初審包" if body.kind == "prelim" else "打包完整檔"
            if body.kind == "prelim":
                return submission.build_prelim(ctx, cid, body.dest, job.progress)
            return submission.build_full(ctx, cid, body.dest, body.zip, job.progress)

        return jobs.submit("package", "打包投稿檔案", run).to_dict()

    # ------------------------------------------------------------ exhibition

    def _show(xid: int) -> dict:
        try:
            return exhibition.state(ctx, xid)
        except KeyError:
            raise HTTPException(404, "找不到這個展覽")

    @app.get("/api/exhibitions")
    def exhibitions():
        return exhibition.listing(ctx)

    @app.post("/api/exhibitions")
    def create_exhibition(body: ExhibitionIn):
        return _show(exhibition.create(ctx, body.name or "", body.spec))

    @app.get("/api/exhibitions/{xid}")
    def get_exhibition(xid: int):
        return _show(xid)

    @app.put("/api/exhibitions/{xid}")
    def put_exhibition(xid: int, body: ExhibitionIn):
        _show(xid)
        exhibition.update(ctx, xid, body.name, body.spec)
        return _show(xid)

    @app.delete("/api/exhibitions/{xid}")
    def delete_exhibition(xid: int):
        exhibition.delete(ctx, xid)
        return {"ok": True}

    @app.post("/api/exhibitions/{xid}/propose")
    def exhibition_propose(xid: int):
        """Series ideas found in the library. On-device only."""
        _show(xid)

        def run(job):
            job.stage = "尋找系列主題"
            ideas = exhibition.propose(ctx, xid, True, job.progress)
            return {"ideas": len(ideas), "named": sum(1 for i in ideas if i["named_by"])}

        return jobs.submit("exhibit_propose", "主題提案", run).to_dict()

    @app.post("/api/exhibitions/{xid}/theme")
    def exhibition_theme(xid: int, body: ThemeIn):
        _show(xid)
        exhibition.choose(ctx, xid, body.key, body.text, body.seeds)
        return _show(xid)

    @app.get("/api/exhibitions/{xid}/choices")
    def exhibition_choices(xid: int):
        """Photos to start a theme from: the user's library picks first, then the best printable ones."""
        _show(xid)
        return exhibition.choices(ctx, xid)

    @app.put("/api/exhibitions/{xid}/pool")
    def exhibition_pool(xid: int, body: PoolIn):
        _show(xid)
        exhibition.set_pool(ctx, xid, body.excluded, body.pinned)
        return _show(xid)

    @app.get("/api/exhibitions/{xid}/outgoing")
    def exhibition_outgoing(xid: int):
        """What curation would send to the external model, shown before anything is sent."""
        _show(xid)
        out = exhibition.outgoing(ctx, xid)
        out["via"] = "cli" if cloud.via_cli(ctx.settings, ctx.settings.cloud.provider) else "api"
        out["provider"] = cloud.LABELS.get(out["provider"], out["provider"])
        return out

    @app.post("/api/exhibitions/{xid}/curate")
    def exhibition_curate(xid: int, body: ModeIn):
        _show(xid)
        if body.mode not in ("cloud", "local"):
            raise HTTPException(400, "不支援的策展方式")

        def run(job):
            job.stage = "策展"
            return exhibition.curate(ctx, xid, body.mode, job.progress)

        return jobs.submit("exhibit_curate", "策展", run).to_dict()

    @app.patch("/api/exhibitions/{xid}/works/{pid}")
    def exhibition_work(xid: int, pid: int, body: WorkIn):
        _show(xid)
        exhibition.update_work(ctx, xid, pid, body.model_dump(exclude_none=True))
        return _show(xid)

    @app.post("/api/exhibitions/{xid}/works/{pid}/arrange")
    def exhibition_arrange(xid: int, pid: int, body: MoveIn):
        """Moves a work along the wall, swaps it with a reserve, or changes whether it hangs at all."""
        _show(xid)
        try:
            if body.swap_with is not None:
                exhibition.swap(ctx, xid, pid, body.swap_with)
            elif body.role is not None:
                exhibition.set_role(ctx, xid, pid, body.role)
            elif body.by:
                exhibition.move(ctx, xid, pid, body.by)
        except KeyError:
            raise HTTPException(404, "找不到這張照片")
        return _show(xid)

    @app.post("/api/exhibitions/{xid}/works/{pid}/questions")
    def exhibition_questions(xid: int, pid: int):
        _show(xid)
        return {"questions": exhibition.ask_background(ctx, xid, pid)}

    @app.post("/api/exhibitions/{xid}/copy")
    def exhibition_copy(xid: int, body: CopyIn):
        """Titles and captions from text alone. No photo is uploaded."""
        _show(xid)
        out = exhibition.write_copy(ctx, xid, body.only_empty, body.use_cloud)
        return {**out, **_show(xid)}

    @app.post("/api/exhibitions/{xid}/frame")
    def exhibition_frame(xid: int, body: CopyIn):
        """The series title, statement and chapter names again, from text alone. The works and their order stay."""
        _show(xid)
        try:
            out = exhibition.rewrite_frame(ctx, xid, body.use_cloud)
        except ValueError as e:
            raise HTTPException(400, str(e))
        return {"written": out, **_show(xid)}

    @app.post("/api/exhibitions/{xid}/frame/restore")
    def exhibition_frame_restore(xid: int):
        _show(xid)
        if not exhibition.restore_frame(ctx, xid):
            raise HTTPException(400, "沒有可以還原的文字。")
        return _show(xid)

    @app.post("/api/exhibitions/{xid}/level")
    def exhibition_level(xid: int, body: LevelIn):
        """Levels the works that lean: the ones named, or all of them. The originals are not touched."""
        _show(xid)
        out = exhibition.straighten(ctx, xid, body.photo_ids)
        return {"levelled": out, **_show(xid)}

    @app.post("/api/exhibitions/{xid}/profile/questions")
    def exhibition_profile_questions(xid: int):
        _show(xid)
        exhibition.ask_profile(ctx, xid)
        return _show(xid)

    @app.put("/api/exhibitions/{xid}/profile")
    def exhibition_profile(xid: int, body: ProfileIn):
        _show(xid)
        exhibition.set_profile(ctx, xid, body.model_dump(exclude_none=True))
        return _show(xid)

    @app.post("/api/exhibitions/{xid}/profile/write")
    def exhibition_profile_write(xid: int, body: CopyIn):
        _show(xid)
        out = exhibition.write_profile(ctx, xid, body.use_cloud)
        return {"written": out, **_show(xid)}

    @app.get("/api/exhibitions/{xid}/poster")
    def exhibition_poster(xid: int):
        """The poster at screen size, to look at before exporting."""
        _show(xid)
        return Response(exhibition.poster_preview(ctx, xid), media_type="image/jpeg", headers={"Cache-Control": "no-store"})

    @app.get("/api/exhibitions/{xid}/book/page/{n}")
    def exhibition_book_page(xid: int, n: int):
        """One page of the photobook at screen size; 0 is the front cover."""
        _show(xid)
        try:
            data = book.preview(ctx, xid, n)
        except KeyError:
            raise HTTPException(404, "沒有這一頁")
        return Response(data, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})

    @app.post("/api/exhibitions/{xid}/package")
    def exhibition_package(xid: int, body: HandInIn):
        _show(xid)

        def run(job):
            job.stage = "製作印刷檔" if is_book else "製作展覽交件"
            return exhibition.build(ctx, xid, body.dest, body.zip, job.progress)

        is_book = exhibition.get(ctx, xid)["spec"]["kind"] == "book"
        return jobs.submit("exhibit_package", "攝影集印刷檔" if is_book else "展覽交件", run).to_dict()

    @app.post("/api/exhibitions/{xid}/reveal")
    def exhibition_reveal(xid: int, body: RevealIn):
        _show(xid)
        folder = exhibition.package_folder(ctx, xid, body.at)
        if folder is None:
            raise HTTPException(404, "這個資料夾已經不在原本的位置")
        _show_in_file_manager(str(folder))
        return {"ok": True}

    # ------------------------------------------------------------- gatherings

    def _party(gid: int) -> dict:
        try:
            return party.state(ctx, gid)
        except KeyError:
            raise HTTPException(404, "找不到這個聚會")

    @app.get("/api/parties")
    def parties():
        return party.listing(ctx)

    @app.post("/api/parties")
    def create_party(body: PartyIn):
        return _party(party.create(ctx, body.name or "", body.events or [], body.spec))

    @app.get("/api/parties/{gid}")
    def get_party(gid: int):
        return _party(gid)

    @app.put("/api/parties/{gid}")
    def put_party(gid: int, body: PartyIn):
        _party(gid)
        party.update(ctx, gid, body.name, body.spec)
        return _party(gid)

    @app.delete("/api/parties/{gid}")
    def delete_party(gid: int):
        party.delete(ctx, gid)
        return {"ok": True}

    @app.post("/api/parties/{gid}/prepare")
    def party_prepare(gid: int, body: PrepareIn):
        """Faces, the on-device reading of each photo, the parts of the evening and a selection. Nothing leaves the computer."""
        _party(gid)
        return jobs.submit("party_prepare", "整理聚會照片", lambda job: party.prepare(ctx, gid, job, body.faces, body.look, body.redo)).to_dict()

    @app.post("/api/parties/{gid}/choose")
    def party_choose(gid: int):
        _party(gid)
        return {**party.choose(ctx, gid), **_party(gid)}

    @app.patch("/api/parties/{gid}/photos/{photo_id}")
    def party_mine(gid: int, photo_id: int, body: MineIn):
        _party(gid)
        party.decide(ctx, gid, photo_id, body.mine)
        return _party(gid)

    @app.put("/api/parties/{gid}/parts/{k}")
    def party_part(gid: int, k: int, body: TitleIn):
        _party(gid)
        try:
            party.rename_part(ctx, gid, k, body.title)
        except KeyError:
            raise HTTPException(404, "沒有這一段")
        return _party(gid)

    @app.post("/api/parties/{gid}/bursts")
    def party_burst(gid: int, body: BurstIn):
        """A race day: which frame of a burst is kept, or none of it."""
        _party(gid)
        try:
            sport.pick(ctx, gid, body.photo_id, body.action)
        except KeyError:
            raise HTTPException(404, "這張不在這個照片集裡")
        except ValueError:
            raise HTTPException(400, "不支援的動作")
        return _party(gid)

    @app.get("/api/photos/{photo_id}/faces")
    def faces_in_photo(photo_id: int):
        """Where the faces are in a photo, 0-1 of its width and height, for clicking on someone."""
        return [{k: f[k] for k in ("id", "x", "y", "w", "h", "px", "known")} for f in faces.in_photos(ctx, [photo_id]).get(photo_id, [])]

    @app.get("/api/faces/{face_id}.jpg")
    def face_crop(face_id: int):
        try:
            data = faces.crop(ctx, face_id)
        except KeyError:
            raise HTTPException(404, "找不到這張臉")
        return Response(data, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})

    @app.get("/api/people/{person}")
    def person_faces(person: int, party_id: int | None = None):
        ids = [r["photo_id"] for r in ctx.db.all("SELECT photo_id FROM party_photos WHERE party_id=?", (party_id,))] if party_id else None
        for pe in faces.people(ctx, ids):
            if pe["id"] == person:
                return pe
        raise HTTPException(404, "找不到這個人")

    @app.put("/api/people/{person}")
    def put_person(person: int, body: PersonIn):
        try:
            if body.into is not None:
                faces.merge(ctx, person, body.into)
                person = body.into
            if body.name is not None:
                person = faces.name(ctx, person, body.name)
            if body.hidden is not None:
                faces.hide(ctx, person, body.hidden)
        except KeyError:
            raise HTTPException(404, "找不到這個人")
        return {"id": person}

    @app.post("/api/faces/{face_id}/not")
    def face_not_them(face_id: int):
        try:
            faces.not_them(ctx, face_id)
        except KeyError:
            raise HTTPException(404, "找不到這張臉")
        return {"ok": True}

    @app.post("/api/parties/{gid}/retouch")
    def party_retouch(gid: int):
        """Gentle edits proposed by the on-device model for the photos to be shared. Nothing is applied."""
        st = _party(gid)
        ids = party.chosen_ids(ctx, gid)
        race = st["kind"] == "sport"

        def run(job):
            job.stage = "地端模型後製"
            return retouch_batch.run(ctx, job, 0, "all", False, 1, ids=ids, note=sport.GENTLE if race else party.GENTLE)

        return jobs.submit("retouch_batch", "比賽照片後製" if race else "聚會照片後製", run).to_dict()

    @app.post("/api/parties/{gid}/retouch/decide")
    def party_retouch_decide(gid: int, body: PartyDecideIn):
        if body.action not in ("accept", "reject"):
            raise HTTPException(400, "不支援的動作")
        st = _party(gid)
        out = retouch_batch.decide(ctx, st["retouch"]["pending"], body.action)
        return {"done": out["done"], "skipped": out["skipped"], **_party(gid)}

    @app.get("/api/parties/{gid}/words/text")
    def party_words_text(gid: int):
        """Exactly what the writer is given. Text only."""
        _party(gid)
        return {"text": party.words_text(ctx, gid)}

    @app.post("/api/parties/{gid}/words")
    def party_words(gid: int, body: CopyIn):
        _party(gid)
        party.write_words(ctx, gid, body.use_cloud)
        return _party(gid)

    @app.put("/api/parties/{gid}/words")
    def party_words_edit(gid: int, body: dict):
        _party(gid)
        party.set_words(ctx, gid, body)
        return _party(gid)

    @app.get("/api/parties/{gid}/estimate")
    def party_estimate(gid: int):
        _party(gid)
        return party.estimate(ctx, gid)

    @app.get("/api/parties/{gid}/cover")
    def party_cover(gid: int):
        st = _party(gid)
        ids = party.chosen_ids(ctx, gid)
        if not ids:
            raise HTTPException(404, "還沒有選好照片")
        rows = party._rows(ctx, gid)
        part = party._part_of(rows, st["segments"]) if st["segments"] else {}
        tiles = [imaging.load_image(ctx.look(ph, 640))[0].convert("RGB") for ph in party.highlights(rows, ids, part)]
        day = next((f for f in party._event_facts(ctx, party.get(ctx, gid)) if f), "")
        im = party.collage(tiles, st["name"], f"{day}　{len(ids)} 張".strip(), side=1200)
        return Response(imaging.jpeg_bytes(im, 85), media_type="image/jpeg", headers={"Cache-Control": "no-store"})

    @app.post("/api/parties/{gid}/package")
    def party_package(gid: int, body: HandInIn):
        _party(gid)

        def run(job):
            job.stage = "輸出分享照片"
            return party.build(ctx, gid, body.dest, body.zip, job.progress)

        return jobs.submit("party_package", "輸出聚會照片", run).to_dict()

    @app.post("/api/parties/{gid}/reveal")
    def party_reveal(gid: int, body: RevealIn):
        _party(gid)
        folder = party.package_folder(ctx, gid, body.at)
        if folder is None:
            raise HTTPException(404, "這個資料夾已經不在原本的位置")
        _show_in_file_manager(str(folder))
        return {"ok": True}

    # ---------------------------------------------------------- mentor mode

    def _scope(scope: str, sid: int | None) -> tuple[str, int | None]:
        if scope not in ("event", "library") or (scope == "event" and sid is None):
            raise HTTPException(400, "不支援的檢討範圍")
        return scope, (sid if scope == "event" else None)

    @app.get("/api/mentor/photo/{pid}")
    def mentor_photo(pid: int):
        """Settings, measured findings and the day's light for one photo. No model is called."""
        try:
            return mentor.photo(ctx, pid)
        except KeyError:
            raise HTTPException(404, "找不到這張照片")

    @app.post("/api/mentor/photo/{pid}/advise")
    def mentor_advise(pid: int):
        """The on-device model says what to do in front of the same scene next time. No tokens."""
        try:
            return {"advice": mentor.advise(ctx, pid), "model": local_vlm.LocalVLM(ctx.settings.local, role="judge").model}
        except KeyError:
            raise HTTPException(404, "找不到這張照片")

    @app.post("/api/mentor/pair")
    def mentor_pair(body: PairIn):
        try:
            return mentor.explain_pair(ctx, body.better, body.worse)
        except KeyError:
            raise HTTPException(404, "找不到這兩張照片")

    @app.get("/api/mentor/overview")
    def mentor_overview():
        reviews = {(r["scope"], r["scope_id"]): r for r in ctx.db.all(
            "SELECT scope, scope_id, created_at, provider, review FROM reviews ORDER BY id")}  # fmt: skip

        def brief(key):
            r = reviews.get(key)
            if r is None:
                return None
            text = json.loads(r["review"]) if r["review"] else None
            return {"created_at": r["created_at"], "provider": r["provider"], "headline": text["headline"] if text else None}

        events = [{**dict(e), "review": brief(("event", e["id"]))} for e in ctx.db.all(
            "SELECT id, title, place, start_ts, end_ts, cover_id, count FROM events ORDER BY (start_ts IS NULL), start_ts DESC")]  # fmt: skip
        return {
            "photos": ctx.db.val("SELECT COUNT(*) FROM photos WHERE error IS NULL"),
            "library": brief(("library", None)),
            "events": events,
            "exercises": mentor.exercises(ctx),
            "plans": shootplan.listing(ctx),
            "genres": shootplan.GENRES,
            "gear": shootplan.gear(ctx),
        }

    @app.get("/api/gear")
    def gear_state():
        """The bodies and lenses in the library and how they are used, with the settings lessons written so far."""
        return gear.state(ctx)

    @app.post("/api/gear/outgoing")
    def gear_outgoing(body: GearIn):
        return gear.outgoing(ctx, body.cameras, body.notes)

    @app.post("/api/gear/write")
    def gear_write(body: GearIn):
        if body.mode not in ("cloud", "local"):
            raise HTTPException(400, "不支援的方式")

        def run(job):
            job.stage = "寫設備設定教學"
            return gear.write(ctx, body.cameras, body.notes, body.mode, job.progress, job.cancelled)

        return jobs.submit("gear_guide", "寫設備設定教學", run).to_dict()

    @app.get("/api/mentor/review")
    def mentor_get_review(scope: str, id: int | None = None):
        scope, sid = _scope(scope, id)
        return mentor.get_review(ctx, scope, sid) or {"id": None, "scope": scope, "scope_id": sid}

    @app.get("/api/mentor/outgoing")
    def mentor_outgoing(scope: str, id: int | None = None):
        """What a review would send to the external model, shown before anything is sent."""
        scope, sid = _scope(scope, id)
        try:
            out = mentor.outgoing(ctx, scope, sid)
        except KeyError:
            raise HTTPException(404, "找不到這個事件")
        out["image_px"] = 384
        out["via"] = "cli" if cloud.via_cli(ctx.settings, ctx.settings.cloud.provider) else "api"
        out["provider"] = cloud.LABELS.get(out["provider"], out["provider"])
        return out

    @app.post("/api/mentor/review")
    def mentor_review(body: ReviewIn):
        scope, sid = _scope(body.scope, body.id)
        if body.mode not in ("cloud", "local", "stats"):
            raise HTTPException(400, "不支援的講評方式")

        def run(job):
            job.stage = "拍攝檢討" if scope == "event" else "拍攝習慣診斷"
            return mentor.review(ctx, scope, sid, body.mode, job.progress)

        return jobs.submit("mentor_review", "大師講評", run).to_dict()

    @app.patch("/api/mentor/exercises/{eid}")
    def mentor_exercise(eid: int, body: StatusIn):
        mentor.set_exercise(ctx, eid, body.status)
        return mentor.exercises(ctx)

    @app.get("/api/mentor/places")
    def mentor_places(q: str = ""):
        return shootplan.places(ctx, q)

    @app.post("/api/mentor/plan")
    def mentor_plan(body: PlanIn):
        """Light timetable and starting settings are computed offline; the shot list comes from the on-device model."""
        return shootplan.make(ctx, **body.model_dump())

    @app.get("/api/mentor/plan/{pid}")
    def mentor_get_plan(pid: int):
        try:
            return shootplan.get(ctx, pid)
        except KeyError:
            raise HTTPException(404, "找不到這份計畫")

    @app.delete("/api/mentor/plan/{pid}")
    def mentor_delete_plan(pid: int):
        shootplan.delete(ctx, pid)
        return {"ok": True}

    @app.get("/api/mentor/plan/{pid}/sheet")
    def mentor_sheet(pid: int):
        try:
            return Response(shootplan.cheatsheet(ctx, pid), media_type="text/html; charset=utf-8", headers={"Cache-Control": "no-store"})
        except KeyError:
            raise HTTPException(404, "找不到這份計畫")

    @app.post("/api/mentor/plan/{pid}/export")
    def mentor_export(pid: int, body: DestIn):
        try:
            return shootplan.export(ctx, pid, body.dest)
        except KeyError:
            raise HTTPException(404, "找不到這份計畫")

    # ----------------------------------------------------- contest wizard

    @app.exception_handler(ValueError)
    async def value_error(_, e: ValueError):
        return JSONResponse({"detail": str(e)}, status_code=400)

    @app.get("/api/wizard/questions")
    def wizard_questions():
        return {"questions": wizard.QUESTIONS}

    @app.post("/api/wizard/parse")
    def wizard_parse(body: WizardIn):
        if len(body.text.strip()) < 20:
            raise HTTPException(400, "請貼上比賽簡章的內容。")
        return wizard.parse_announcement(ctx, body.text)

    @app.post("/api/wizard/followups")
    def wizard_followups(body: WizardIn):
        return {"questions": wizard.followups(ctx, body.draft)}

    @app.post("/api/wizard/examples")
    def wizard_examples(body: WizardIn):
        return wizard.examples(ctx, body.draft, body.round, body.labels)

    @app.post("/api/wizard/insight")
    def wizard_insight(body: WizardIn):
        return wizard.insight(ctx, body.draft, body.labels)

    @app.post("/api/wizard/preview")
    def wizard_preview(body: WizardIn):
        return wizard.preview(ctx, body.draft)

    @app.post("/api/wizard/create")
    def wizard_create(body: WizardIn):
        """Turns the finished draft into a contest. The rubric is written in a separate step."""
        d = body.draft
        fields = wizard.to_contest(d, d.get("sizes") or wizard.preview(ctx, d)["sizes"])
        cid = contest.create(ctx, fields["name"], fields["theme"], fields["rules"], fields["notes"], fields["scope"],
                             fields["sizes"], True, int(d.get("max_per_event") or 0),
                             {k: fields[k] for k in contest.BRIEF_EXTRA})  # fmt: skip
        return contest.state(ctx, cid)

    # --------------------------------------------------------------- seminar

    @app.get("/api/seminar")
    def seminar_overview(n: int = seminar.DEFAULT_PHOTOS, ids: str = ""):
        """The notebook, past seminars, and what the next one would send out: chosen automatically, or the photos named."""
        chosen = [int(x) for x in ids.split(",") if x.strip().isdigit()]
        return {**seminar.overview(ctx), "outgoing": seminar.outgoing(ctx, n, chosen or None)}

    @app.get("/api/seminar/choices")
    def seminar_choices(source: str = "picks"):
        """Photos to choose from by hand, with how often each has been discussed."""
        return seminar.choices(ctx, "all" if source == "all" else "picks")

    @app.post("/api/seminar/run")
    def seminar_run(body: SeminarIn):
        def run(job):
            job.stage = "模型研習"
            return seminar.run(ctx, body.photo_ids, body.n, job.progress, job.cancelled)

        return jobs.submit("seminar", "模型研習", run).to_dict()

    @app.get("/api/seminar/{sid}")
    def seminar_get(sid: int):
        try:
            return seminar.get(ctx, sid)
        except KeyError:
            raise HTTPException(404, "找不到這場研習")

    def _kind(kind: str) -> str:
        if kind not in notebook.INTRO:
            raise HTTPException(400, "沒有這種筆記")
        return kind

    @app.put("/api/seminar/knowledge")
    def seminar_rules(body: RulesIn, kind: str = "judge"):
        """The user edits a notebook by hand. It becomes a new version, like any other change."""
        return notebook.save(ctx, body.rules, "", "user", None, _kind(kind))

    @app.post("/api/seminar/knowledge/{kid}/restore")
    def seminar_restore(kid: int, kind: str = "judge"):
        """Puts an earlier version of a notebook back in use. 0 means the time before there was one."""
        try:
            return notebook.activate(ctx, kid or None, _kind(kind))
        except KeyError:
            raise HTTPException(404, "找不到這個版本")

    # ------------------------------------------------------- masters collection

    @app.get("/api/masters")
    def masters_list():
        return masters.listing(ctx)

    @app.post("/api/masters/themes")
    def masters_themes(body: ThemesIn):
        """What the user's photos are about, worked out by the on-device model. Nothing leaves the machine."""
        return masters.themes(ctx, "all" if body.source == "all" else "picks")

    @app.post("/api/masters/outgoing")
    def masters_outgoing(body: FindIn):
        return masters.outgoing(ctx, body.themes, body.web)

    @app.post("/api/masters/find")
    def masters_find(body: FindIn):
        if not body.commons and not body.web:
            raise HTTPException(400, "請至少選一個來源。")

        def run(job):
            job.stage = "尋找大師作品"
            return masters.find(ctx, body.themes, body.per_theme, body.commons, body.web, job.progress, job.cancelled)

        return jobs.submit("masters_find", "尋找大師作品", run).to_dict()

    @app.patch("/api/masters/{mid}")
    def masters_decide(mid: int, body: StatusIn):
        try:
            masters.decide(ctx, mid, body.status)
        except KeyError:
            raise HTTPException(404)
        except ValueError:
            raise HTTPException(400, "不支援的狀態")
        return masters.listing(ctx)

    @app.get("/api/masters/{mid}/image")
    def masters_image(mid: int):
        try:
            p = masters.image_path(ctx, mid)
        except KeyError:
            raise HTTPException(404)
        if not p.exists():
            raise HTTPException(404)
        return FileResponse(p, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})

    @app.post("/api/masters/study")
    def masters_study(body: StudyIn):
        def run(job):
            job.stage = "研讀大師作品"
            return masters.study(ctx, body.ids, body.n, job.progress, job.cancelled)

        return jobs.submit("masters_study", "研讀大師作品", run).to_dict()

    # ------------------------------------------------------- retouching seminar

    @app.get("/api/retouch-seminar")
    def retouch_seminar_overview(n: int = retouch_seminar.DEFAULT_PHOTOS, ids: str = ""):
        chosen = [int(x) for x in ids.split(",") if x.strip().isdigit()]
        return {**retouch_seminar.overview(ctx), "outgoing": retouch_seminar.outgoing(ctx, n, chosen or None)}

    @app.get("/api/retouch-seminar/choices")
    def retouch_seminar_choices(source: str = "picks"):
        return retouch_seminar.choices(ctx, "all" if source == "all" else "picks")

    @app.post("/api/retouch-seminar/run")
    def retouch_seminar_run(body: SeminarIn):
        def run(job):
            job.stage = "後製研習"
            return retouch_seminar.run(ctx, body.photo_ids, body.n, job.progress, job.cancelled)

        return jobs.submit("retouch_seminar", "後製研習", run).to_dict()

    @app.get("/api/retouch-seminar/{sid}")
    def retouch_seminar_get(sid: int):
        try:
            return retouch_seminar.get(ctx, sid)
        except KeyError:
            raise HTTPException(404, "找不到這場研習")

    @app.post("/api/retouch-seminar/{sid}/adopt")
    def retouch_seminar_adopt(sid: int, body: AdoptIn):
        """Makes one of the seminar's versions the photo's edit. Only ever at the user's say-so."""
        try:
            return retouch_seminar.adopt(ctx, sid, body.photo_id, body.version)
        except KeyError:
            raise HTTPException(404, "找不到這個版本")

    # ------------------------------------------------------------ model evaluation

    @app.get("/api/bench")
    def bench_state():
        return {**bench.candidates(ctx), "history": bench.history(ctx), "teachers": [t["name"] for t in seminar._panel(ctx)],
                "default_photos": bench.PHOTOS, "max_models": bench.MAX_MODELS, "variants": bench.variants(ctx)}  # fmt: skip

    @app.get("/api/bench/flow")
    def bench_flow():
        """The setup, step by step: what is done, what comes next, and the settings in use with what backs them."""
        return bench.flow(ctx)

    @app.post("/api/bench/outgoing")
    def bench_outgoing(body: BenchIn):
        ids = body.photo_ids or bench.pick(ctx, max(4, min(body.n, bench.MAX_PHOTOS)))
        return bench.outgoing(ctx, body.models, ids, body.roles)

    @app.post("/api/bench/run")
    def bench_run(body: BenchIn):
        ids = body.photo_ids or bench.pick(ctx, max(4, min(body.n, bench.MAX_PHOTOS)))

        def run(job):
            job.stage = "評估地端模型"
            return bench.run(ctx, body.models, ids, body.roles, job.progress, job.cancelled)

        return jobs.submit("bench", "評估地端模型", run).to_dict()

    @app.get("/api/bench/{eid}")
    def bench_get(eid: int):
        try:
            return bench.get(ctx, eid)
        except KeyError:
            raise HTTPException(404, "找不到這次評估")

    @app.post("/api/bench/apply")
    def bench_apply(body: BenchApply):
        names = {m["name"] for m in bench.candidates(ctx)["models"]}
        for m in (body.annotator, body.judge):
            if m and m not in names:
                raise HTTPException(400, f"沒有安裝模型 {m}")
        return bench.apply(ctx, body.annotator, body.judge, body.notebooks)

    # ------------------------------------------------------------- colour master

    def _tone(fn):
        try:
            return fn()
        except KeyError:
            raise HTTPException(404, "找不到這個色調範本")
        except ValueError as e:
            raise HTTPException(400, str(e))

    @app.get("/api/tone")
    def tone_state():
        return {"templates": [tone.public(t) for t in tone.templates(ctx)], **tone.listing(ctx),
                "exhibitions": [{"id": r["id"], "name": r["name"]} for r in ctx.db.all("SELECT id, name FROM exhibitions ORDER BY id DESC")]}  # fmt: skip

    @app.post("/api/tone/templates")
    def tone_create(body: TemplateIn):
        return _tone(lambda: tone.public(tone.create(ctx, body.name, body.photo_ids, body.note)))

    @app.patch("/api/tone/templates/{tid}")
    def tone_rename(tid: int, body: TemplatePatch):
        return _tone(lambda: tone.public(tone.update(ctx, tid, body.name, body.note)))

    @app.delete("/api/tone/templates/{tid}")
    def tone_delete(tid: int):
        tone.delete(ctx, tid)
        return {"ok": True}

    @app.post("/api/tone/apply")
    def tone_apply(body: ToneIn):
        """The edit a template would give a photo. Nothing is saved: the editor shows it and the user keeps it or not."""
        _photo_or_404(body.photo_id)
        return _tone(lambda: tone.propose(ctx, body.photo_id, body.key, body.strength, body.mode, body.correct, body.current))

    @app.post("/api/tone/used")
    def tone_used(body: ToneIn):
        tone.record(ctx, body.photo_id, body.key)
        return {"ok": True}

    @app.post("/api/tone/recommend")
    def tone_recommend(body: ToneIn):
        _photo_or_404(body.photo_id)
        return tone.recommend(ctx, body.photo_id, use_model=body.use_model, strength=body.strength)

    @app.post("/api/tone/judge")
    def tone_judge(body: ToneIn):
        """The external model scores the photo as it is and with each template, blind. Costs tokens."""
        _photo_or_404(body.photo_id)
        if not body.keys:
            raise HTTPException(400, "請至少選一個色調")
        try:
            return tone.judge(ctx, body.photo_id, body.keys, body.strength)
        except CloudError as e:
            raise HTTPException(502, str(e))

    @app.post("/api/tone/batch")
    def tone_batch(body: ToneBatchIn):
        ids = tone.scope_ids(ctx, body.scope, body.exhibition_id)
        _tone(lambda: tone.get(ctx, body.key))

        def run(job):
            job.stage = "套用色調"
            return tone.batch(ctx, job, body.key, ids, body.strength, body.mode, body.correct)

        return jobs.submit("tone_batch", "套用色調", run).to_dict()

    @app.post("/api/tone/decide")
    def tone_decide(body: DecideIn):
        return _tone(lambda: tone.decide(ctx, body.ids, body.action))

    @app.get("/api/tone/consistency/{xid}")
    def tone_consistency(xid: int):
        return tone.consistency(ctx, xid)

    # ---------------------------------------------------------- batch retouch

    @app.get("/api/retouch-batch")
    def retouch_batch_state(scope: str = "picks", edges: bool = False):
        """Proposals waiting for the user, the ones taken, and what a new run would cover."""
        return {**retouch_batch.listing(ctx), "plan": retouch_batch.plan(ctx, "all" if scope == "all" else "picks", edges),
                "knowledge": notebook.current(ctx, "retouch")["id"]}  # fmt: skip

    @app.post("/api/retouch-batch/run")
    def retouch_batch_run(body: BatchIn):
        def run(job):
            job.stage = "地端模型批次後製"
            return retouch_batch.run(ctx, job, max(0, body.limit), "all" if body.scope == "all" else "picks", body.edges, body.rounds)

        return jobs.submit("retouch_batch", "地端模型批次後製", run).to_dict()

    @app.post("/api/retouch-batch/decide")
    def retouch_batch_decide(body: DecideIn):
        """Takes proposals, turns them down, or takes back ones that were taken. Only ever at the user's say-so."""
        try:
            return retouch_batch.decide(ctx, body.ids, body.action)
        except ValueError:
            raise HTTPException(400, "不支援的動作")

    # -------------------------------------------------------------- settings

    @app.get("/api/settings")
    def get_settings():
        return {
            "settings": ctx.settings.model_dump(),
            "keys": {p: config.key_source(p) for p in cloud.PROVIDERS},
            "providers": cloud.LABELS,
            "efforts": {f"{p}/{a}": v for (p, a), v in cloud.EFFORTS.items()},
            "suggested": cloud.SUGGESTED,
            "retired": cloud.RETIRED,
            "cli_capable": list(cloud.CLI_CAPABLE),
            "access": {p: list(v) for p, v in cloud.ACCESS.items()},
            "models": {f"{p}/{a}": [{"id": m, "note": note} for m, note in v] for (p, a), v in cloud.MODELS.items()},
            "panel": [{**sp, "name": cloud.describe(sp)} for sp in cloud.panel_specs(ctx.settings)],
            "max_panel": cloud.MAX_PANEL,
        }

    @app.put("/api/settings")
    def put_settings(body: dict):
        try:
            new = config.Settings.model_validate(body)
        except Exception as e:
            raise HTTPException(400, f"設定格式不正確：{e}")
        regroup_needed = new.analysis != ctx.settings.analysis
        ctx.settings = new
        ctx.save_settings()
        local_cache["t"] = 0.0
        return {"ok": True, "regroup_needed": regroup_needed}

    @app.post("/api/keys")
    def set_key(body: KeyIn):
        if body.provider not in cloud.PROVIDERS:
            raise HTTPException(400, "不支援的外部模型")
        where = config.set_api_key(body.provider, body.key)
        return {"stored": where if body.key.strip() else None, "source": config.key_source(body.provider)}

    @app.get("/api/models/local")
    def models_local():
        return local_status(force=True)

    @app.get("/api/models/cloud/{provider}")
    def models_cloud(provider: str, access: str | None = None):
        """What the vendor itself lists right now, for the way of reaching it in use or the one named."""
        if provider not in cloud.PROVIDERS:
            raise HTTPException(404)
        return {"models": cloud.build(ctx.settings, {"provider": provider, **({"access": access} if access else {})}).list_models()}

    @app.get("/api/cli/{provider}")
    def cli_info(provider: str):
        """Is the vendor's command-line tool installed and signed in?"""
        from .cloud.cli import PROGRAM, cli_status

        if provider not in PROGRAM:  # a provider's own tool, or "agy"
            raise HTTPException(404)
        return cli_status(provider, ctx.settings.cloud.cli_paths.get(provider, ""))

    @app.post("/api/cloud/test")
    def cloud_test(body: dict | None = None):
        """One tiny real request (text plus a small generated picture): the current provider, or the one `spec` describes."""
        from PIL import Image as _Image

        prov = cloud.build(ctx.settings, (body or {}).get("spec"))
        swatch = _Image.new("RGB", (96, 96), (200, 40, 40))
        schema = {
            "type": "object",
            "properties": {"colour": {"type": "string"}, "ok": {"type": "boolean"}},
            "required": ["colour", "ok"],
            "additionalProperties": False,
        }
        res = prov.generate(
            system="你是測試助手，只輸出 JSON。",
            parts=["這是一張純色的測試圖片：", cloud.Img(imaging.jpeg_bytes(swatch)), "請在 colour 用繁體中文寫出它的顏色，ok 填 true。"],
            schema=schema, max_tokens=2000,
        )  # fmt: skip
        contest.log_call(ctx, res, prov.name, "test", None)
        colour = str(res.data.get("colour", "")).lower()
        return {"ok": True, "answer": res.data, "model": res.model, "seconds": round(res.seconds, 1),
                "tokens": res.input_tokens + res.output_tokens,
                # a route that answers but never opened the picture is no use for judging photos
                "image_ok": "紅" in colour or "red" in colour}  # fmt: skip

    @app.get("/api/usage")
    def usage():
        rows = ctx.db.all(
            "SELECT provider, model, COUNT(*) calls, SUM(images) images, SUM(input_tokens) i, SUM(output_tokens) o "
            "FROM cloud_calls GROUP BY provider, model ORDER BY MAX(ts) DESC"
        )
        s = ctx.settings.cloud
        out = []
        for r in rows:
            d = dict(r)
            d["cost"] = round((d["i"] * s.price_in + d["o"] * s.price_out) / 1e6, 4) if (s.price_in or s.price_out) else None
            out.append(d)
        return {"models": out, "total_tokens": sum(d["i"] + d["o"] for d in out)}

    # ------------------------------------------------------------------- UI

    app.mount("/", StaticFiles(directory=WEB, html=True), name="web")
    return app
