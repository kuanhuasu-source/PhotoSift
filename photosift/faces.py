"""Who is in the photos, worked out on the device.

Two small open models do it with OpenCV: YuNet finds faces (MIT licence, 0.2 MB) and SFace
turns each face into 128 numbers that are close for the same person (Apache 2.0, 39 MB).
They are downloaded once, checked against a fixed checksum, and kept in the data folder.
Faces, their numbers and the names the user gives never leave the computer.

Grouping is cautious. A face joins a named person only when it is clearly close to that person.
The faces left over are grouped among themselves, and a group needs two faces to become a
person. What the user says always stands: a face they moved stays put, and a face they said
is not someone is never put back.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from pathlib import Path

import numpy as np
from PIL import Image

from . import imaging
from .context import Ctx

MODELS = {
    "detect": ("face_detection_yunet_2023mar.onnx", "https://huggingface.co/opencv/face_detection_yunet/resolve/main/face_detection_yunet_2023mar.onnx",
               "8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4", 232_589),
    "recognise": ("face_recognition_sface_2021dec.onnx", "https://huggingface.co/opencv/face_recognition_sface/resolve/main/face_recognition_sface_2021dec.onnx",
                  "0ba9fbfa01b5270c96627c4ef784da859931e02f04419c829e83484087c34e79", 38_696_353),
}  # fmt: skip
PREVIEW = 1600           # faces are looked for on this preview
MIN_SCORE = 0.8          # YuNet's confidence
MIN_ID_PX = 40           # narrower than this on the preview, a face counts as someone but not as anyone in particular
JOIN = 0.42              # cosine to a known person's average face for a new face to join them
GROUP = 0.40             # cosine to a forming group's average; OpenCV gives 0.363 for one pair of faces
CROP = 160
_lock = threading.Lock()
_engines: dict = {}


class FaceModelError(RuntimeError):
    pass


def model_dir(ctx: Ctx) -> Path:
    return ctx.home / "models" / "faces"


def _sha(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def models_ready(ctx: Ctx) -> bool:
    return all((model_dir(ctx) / name).exists() for name, *_ in MODELS.values())


def ensure_models(ctx: Ctx, progress=lambda done, total, msg: None) -> None:
    """Downloads what is missing. A file that does not match its checksum is thrown away, never used."""
    import httpx

    folder = model_dir(ctx)
    folder.mkdir(parents=True, exist_ok=True)
    for key, (name, url, digest, size) in MODELS.items():
        target = folder / name
        if target.exists():
            continue
        progress(0, size, f"下載人臉模型 {name}（{size / 1e6:.1f} MB，只需要一次）")
        part = target.with_suffix(".part")
        try:
            with httpx.stream("GET", url, follow_redirects=True, timeout=120, headers={"User-Agent": "PhotoSift"}) as r:
                r.raise_for_status()
                got = 0
                with open(part, "wb") as f:
                    for chunk in r.iter_bytes(1 << 20):
                        f.write(chunk)
                        got += len(chunk)
                        progress(got, size, f"下載人臉模型 {name}")
        except httpx.HTTPError as e:
            part.unlink(missing_ok=True)
            raise FaceModelError(f"人臉模型下載失敗（{type(e).__name__}）。請確認網路可以連到 huggingface.co。") from e
        if _sha(part) != digest:
            part.unlink(missing_ok=True)
            raise FaceModelError(f"下載的 {name} 和預期的檔案不同，已經刪除，沒有使用。")
        part.rename(target)


class Engine:
    """YuNet and SFace through OpenCV. `look` takes an upright RGB picture and returns every face in it."""

    def __init__(self, folder: Path):
        import cv2

        cv2.utils.logging.setLogLevel(cv2.utils.logging.LOG_LEVEL_ERROR)  # OpenCV warns about every network it loads
        self.cv2 = cv2
        self.det = cv2.FaceDetectorYN.create(str(folder / MODELS["detect"][0]), "", (320, 320), MIN_SCORE, 0.3, 5000)
        self.rec = cv2.FaceRecognizerSF.create(str(folder / MODELS["recognise"][0]), "")

    def look(self, rgb: np.ndarray) -> list[dict]:
        bgr = np.ascontiguousarray(rgb[:, :, ::-1])
        h, w = bgr.shape[:2]
        self.det.setInputSize((w, h))
        _, found = self.det.detect(bgr)
        out = []
        for f in found if found is not None else []:
            x, y, fw, fh = (float(v) for v in f[:4])
            face = {"box": (max(x, 0) / w, max(y, 0) / h, fw / w, fh / h), "score": float(f[-1]), "px": round(fw), "emb": None, "sharp": None}
            aligned = self.rec.alignCrop(bgr, f)
            grey = self.cv2.cvtColor(aligned, self.cv2.COLOR_BGR2GRAY)
            face["sharp"] = float(self.cv2.Laplacian(grey, self.cv2.CV_64F).var())
            if fw >= MIN_ID_PX:
                e = self.rec.feature(aligned).reshape(-1).astype(np.float32)
                face["emb"] = e / (np.linalg.norm(e) + 1e-9)
            out.append(face)
        return out


def engine(ctx: Ctx):
    """The models, loaded once. Tests put a stand-in in `_engines`."""
    key = str(model_dir(ctx))
    with _lock:
        if key not in _engines:
            ensure_models(ctx)
            _engines[key] = Engine(model_dir(ctx))
        return _engines[key]


# ------------------------------------------------------------------------ scan


def unscanned(ctx: Ctx, photo_ids: list[int]) -> list[int]:
    done = {r["photo_id"] for r in ctx.db.all("SELECT photo_id FROM face_scans")}
    return [p for p in photo_ids if p not in done]


def scan(ctx: Ctx, photo_ids: list[int], progress=lambda done, total, msg: None, cancelled=lambda: False) -> dict:
    """Finds the faces in photos not looked at before. About a tenth of a second a photo on a laptop."""
    todo = unscanned(ctx, photo_ids)
    if todo:
        progress(0, len(todo), "準備人臉模型")
    eng = engine(ctx) if todo else None
    found = 0
    t0 = time.time()
    for i, pid in enumerate(todo):
        if cancelled():
            break
        try:
            im, _ = imaging.load_image(ctx.preview(pid, PREVIEW))
        except OSError:
            continue
        faces = eng.look(np.asarray(im.convert("RGB")))
        with ctx.db.tx() as c:
            c.execute("DELETE FROM faces WHERE photo_id=?", (pid,))
            for f in faces:
                c.execute("INSERT INTO faces(photo_id, x, y, w, h, score, px, sharp, emb) VALUES (?,?,?,?,?,?,?,?,?)",
                          (pid, *f["box"], f["score"], f["px"], f["sharp"], f["emb"].tobytes() if f["emb"] is not None else None))  # fmt: skip
            c.execute("INSERT OR REPLACE INTO face_scans(photo_id, at, found) VALUES (?,?,?)", (pid, time.time(), len(faces)))
        found += len(faces)
        progress(i + 1, len(todo), f"找人臉：{i + 1} / {len(todo)} 張，找到 {found} 張臉（每張約 {(time.time() - t0) / (i + 1):.2f} 秒）")
    return {"scanned": len(todo), "faces": found}


# --------------------------------------------------------------------- cluster


def _vec(blob) -> np.ndarray:
    return np.frombuffer(blob, dtype=np.float32)


def _unit(v: np.ndarray) -> np.ndarray:
    return v / (np.linalg.norm(v) + 1e-9)


def _group(mat: np.ndarray, order: list[int]) -> list[list[int]]:
    """Greedy grouping by average face, one refinement pass, then groups whose averages are close are merged."""
    cents: list[np.ndarray] = []
    members: list[list[int]] = []
    for i in order:
        if cents:
            sims = np.stack(cents) @ mat[i]
            j = int(sims.argmax())
            if sims[j] >= GROUP:
                members[j].append(i)
                cents[j] = _unit(mat[members[j]].mean(0))
                continue
        cents.append(mat[i].copy())
        members.append([i])
    if len(cents) > 1:  # each face to the group it is now closest to
        c = np.stack(cents)
        best = (mat @ c.T).argmax(1)
        members = [[i for i in order if best[i] == j] for j in range(len(cents))]
        members = [m for m in members if m]
        cents = [_unit(mat[m].mean(0)) for m in members]
    merged = True
    while merged and len(members) > 1:
        merged = False
        c = np.stack(cents)
        sim = c @ c.T
        np.fill_diagonal(sim, -1)
        a, b = np.unravel_index(int(sim.argmax()), sim.shape)
        if sim[a, b] >= GROUP:
            members[a] += members[b]
            cents[a] = _unit(mat[members[a]].mean(0))
            del members[b], cents[b]
            merged = True
    return members


def cluster(ctx: Ctx, photo_ids: list[int]) -> dict:
    """Sorts out who is who among the faces in these photos, keeping every decision the user has made."""
    ids = ",".join(str(int(p)) for p in photo_ids) or "NULL"
    with ctx.db.tx() as c:  # forget the program's own guesses in scope; keep the user's, and the ones to named people
        c.execute(f"UPDATE faces SET person_id=NULL WHERE photo_id IN ({ids}) AND by_user=0 AND person_id IN (SELECT id FROM people WHERE name='')")
        c.execute("DELETE FROM people WHERE name='' AND id NOT IN (SELECT person_id FROM faces WHERE person_id IS NOT NULL)")
    known = {}
    for r in ctx.db.all("SELECT person_id, emb FROM faces WHERE person_id IS NOT NULL AND emb IS NOT NULL"):
        known.setdefault(r["person_id"], []).append(_vec(r["emb"]))
    cents = {k: _unit(np.mean(v, 0)) for k, v in known.items()}
    loose = ctx.db.all(f"SELECT id, emb, not_people, px, score FROM faces WHERE photo_id IN ({ids}) AND person_id IS NULL AND emb IS NOT NULL")
    joined = 0
    rest = []
    with ctx.db.tx() as c:
        for r in loose:
            v = _vec(r["emb"])
            no = set(json.loads(r["not_people"] or "[]"))
            best, sim = None, JOIN
            for k, cv in cents.items():
                s = float(cv @ v)
                if k not in no and s >= sim:
                    best, sim = k, s
            if best is not None:
                c.execute("UPDATE faces SET person_id=? WHERE id=?", (best, r["id"]))
                joined += 1
            else:
                rest.append(r)
    made = 0
    if rest:
        mat = np.stack([_vec(r["emb"]) for r in rest])
        order = sorted(range(len(rest)), key=lambda i: -(rest[i]["px"] * rest[i]["score"]))  # clear, large faces seed the groups
        with ctx.db.tx() as c:
            for group in _group(mat, order):
                if len(group) < 2:
                    continue
                pid = c.execute("INSERT INTO people(name, created_at) VALUES ('', ?)", (time.time(),)).lastrowid
                made += 1
                for i in group:
                    no = set(json.loads(rest[i]["not_people"] or "[]"))
                    if pid not in no:
                        c.execute("UPDATE faces SET person_id=? WHERE id=?", (pid, rest[i]["id"]))
    return {"joined": joined, "new_people": made, "faces": len(loose)}


# ---------------------------------------------------------------------- people


def people(ctx: Ctx, photo_ids: list[int] | None = None) -> list[dict]:
    """Everyone in these photos, most often seen first, with the face that shows them best."""
    where = f"AND f.photo_id IN ({','.join(str(int(p)) for p in photo_ids) or 'NULL'})" if photo_ids is not None else ""
    rows = ctx.db.all(f"SELECT f.id, f.photo_id, f.person_id, f.px, f.score, f.sharp, p.name, p.hidden FROM faces f JOIN people p ON p.id=f.person_id "
                      f"WHERE 1=1 {where}")  # fmt: skip
    by: dict[int, dict] = {}
    for r in rows:
        d = by.setdefault(r["person_id"], {"id": r["person_id"], "name": r["name"], "hidden": bool(r["hidden"]), "faces": [], "photos": set()})
        d["faces"].append(r)
        d["photos"].add(r["photo_id"])
    out = []
    for d in by.values():
        cover = max(d["faces"], key=lambda r: r["px"] * r["score"] * min((r["sharp"] or 0) / 100, 1.0))
        out.append({"id": d["id"], "name": d["name"], "hidden": d["hidden"], "faces": len(d["faces"]), "photos": sorted(d["photos"]),
                    "cover_face": cover["id"], "face_ids": [r["id"] for r in d["faces"]]})  # fmt: skip
    out.sort(key=lambda d: (d["hidden"], not d["name"], -len(d["photos"])))
    return out


def unknown_faces(ctx: Ctx, photo_ids: list[int]) -> dict:
    """Faces in these photos that belong to no one: too small to tell, or seen only once."""
    ids = ",".join(str(int(p)) for p in photo_ids) or "NULL"
    r = ctx.db.one(f"SELECT SUM(emb IS NULL) small, SUM(emb IS NOT NULL) single FROM faces WHERE photo_id IN ({ids}) AND person_id IS NULL")
    return {"small": r["small"] or 0, "single": r["single"] or 0}


def name(ctx: Ctx, person_id: int, new: str) -> int:
    """Names someone. A name already in use means the same person: the two are merged. Returns who they are now."""
    new = " ".join(str(new or "").split())[:30]
    if ctx.db.one("SELECT 1 FROM people WHERE id=?", (person_id,)) is None:
        raise KeyError(person_id)
    other = ctx.db.one("SELECT id FROM people WHERE name=? AND id<>? AND name<>''", (new, person_id)) if new else None
    if other:
        merge(ctx, person_id, other["id"])
        return other["id"]
    with ctx.db.tx() as c:
        c.execute("UPDATE people SET name=? WHERE id=?", (new, person_id))
        c.execute("UPDATE faces SET by_user=1 WHERE person_id=?", (person_id,))  # named: these faces are confirmed
    return person_id


def merge(ctx: Ctx, src: int, dst: int) -> None:
    with ctx.db.tx() as c:
        c.execute("UPDATE faces SET person_id=?, by_user=1 WHERE person_id=?", (dst, src))
        c.execute("DELETE FROM people WHERE id=?", (src,))


def hide(ctx: Ctx, person_id: int, hidden: bool) -> None:
    ctx.db.run("UPDATE people SET hidden=? WHERE id=?", (1 if hidden else 0, person_id))


def not_them(ctx: Ctx, face_id: int) -> None:
    """The user says this face is not the person it was put with. It is never put back there."""
    r = ctx.db.one("SELECT person_id, not_people FROM faces WHERE id=?", (face_id,))
    if r is None:
        raise KeyError(face_id)
    no = set(json.loads(r["not_people"] or "[]")) | ({r["person_id"]} if r["person_id"] else set())
    ctx.db.run("UPDATE faces SET person_id=NULL, by_user=1, not_people=? WHERE id=?", (json.dumps(sorted(no)), face_id))


def move(ctx: Ctx, face_id: int, person_id: int) -> None:
    ctx.db.run("UPDATE faces SET person_id=?, by_user=1 WHERE id=?", (person_id, face_id))


def in_photos(ctx: Ctx, photo_ids: list[int]) -> dict[int, list[dict]]:
    """For each photo, the faces in it and whose they are."""
    ids = ",".join(str(int(p)) for p in photo_ids) or "NULL"
    out: dict[int, list[dict]] = {p: [] for p in photo_ids}
    for r in ctx.db.all(f"SELECT f.id, f.photo_id, f.person_id, f.x, f.y, f.w, f.h, f.px, f.sharp, f.emb IS NOT NULL known, p.name, p.hidden "
                        f"FROM faces f LEFT JOIN people p ON p.id=f.person_id WHERE f.photo_id IN ({ids})"):  # fmt: skip
        out.setdefault(r["photo_id"], []).append(dict(r))
    return out


def crop(ctx: Ctx, face_id: int) -> bytes:
    """A square around the face, for putting names to faces. Cut from the preview and kept."""
    path = ctx.home / "faces" / f"{face_id % 256:02x}" / f"{face_id}.jpg"
    if path.exists():
        return path.read_bytes()
    r = ctx.db.one("SELECT photo_id, x, y, w, h FROM faces WHERE id=?", (face_id,))
    if r is None:
        raise KeyError(face_id)
    im, _ = imaging.load_image(ctx.preview(r["photo_id"], PREVIEW))
    W, H = im.size
    cx, cy, side = (r["x"] + r["w"] / 2) * W, (r["y"] + r["h"] / 2) * H, max(r["w"] * W, r["h"] * H) * 1.6
    box = (round(cx - side / 2), round(cy - side / 2), round(cx + side / 2), round(cy + side / 2))
    tile = im.crop(box).resize((CROP, CROP), Image.Resampling.LANCZOS)
    data = imaging.jpeg_bytes(tile, 85)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return data
