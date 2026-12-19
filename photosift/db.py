"""SQLite storage. One connection per thread, WAL so the UI can read while a job writes."""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

import numpy as np

SCHEMA = """
CREATE TABLE IF NOT EXISTS folders (
    id INTEGER PRIMARY KEY,
    path TEXT NOT NULL UNIQUE,
    added_at REAL NOT NULL,
    last_scan REAL
);

CREATE TABLE IF NOT EXISTS photos (
    id INTEGER PRIMARY KEY,
    folder_id INTEGER NOT NULL REFERENCES folders(id) ON DELETE CASCADE,
    path TEXT NOT NULL UNIQUE,
    raw_path TEXT,
    filename TEXT NOT NULL,
    size INTEGER NOT NULL,
    mtime REAL NOT NULL,
    width INTEGER, height INTEGER,
    taken_at TEXT,              -- naive local ISO time
    taken_ts REAL,              -- seconds, for ordering and gaps
    time_source TEXT,           -- exif | mtime
    lat REAL, lon REAL,
    camera TEXT, lens TEXT,
    focal REAL, aperture REAL, shutter TEXT, iso INTEGER,
    -- technical quality (0-100)
    sharp REAL, exposure REAL, contrast REAL, colorful REAL, tech REAL,
    flags TEXT NOT NULL DEFAULT '[]',
    -- embedding-derived
    aesthetic_raw REAL, aesthetic REAL,
    category TEXT, category_top TEXT,
    group_id INTEGER, group_size INTEGER NOT NULL DEFAULT 1, is_best INTEGER NOT NULL DEFAULT 1,
    event_id INTEGER,
    prefilter REAL,             -- combined local score used to order the funnel
    -- local VLM annotation
    caption TEXT, tags TEXT, vlm TEXT, vlm_model TEXT, vlm_score REAL,
    -- user decisions (never touch the files)
    rating INTEGER NOT NULL DEFAULT 0,
    flag TEXT,                  -- pick | reject
    error TEXT
);
CREATE INDEX IF NOT EXISTS photos_ts ON photos(taken_ts);
CREATE INDEX IF NOT EXISTS photos_event ON photos(event_id);
CREATE INDEX IF NOT EXISTS photos_group ON photos(group_id);
CREATE INDEX IF NOT EXISTS photos_category ON photos(category);
CREATE INDEX IF NOT EXISTS photos_folder ON photos(folder_id);

CREATE TABLE IF NOT EXISTS embeddings (
    photo_id INTEGER PRIMARY KEY REFERENCES photos(id) ON DELETE CASCADE,
    model TEXT NOT NULL,
    vec BLOB NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    user_title INTEGER NOT NULL DEFAULT 0,
    start_ts REAL, end_ts REAL,
    place TEXT,
    cover_id INTEGER,
    count INTEGER NOT NULL DEFAULT 0,
    sig TEXT                    -- stable signature so renames survive re-analysis
);

CREATE TABLE IF NOT EXISTS contests (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    created_at REAL NOT NULL,
    brief TEXT NOT NULL,        -- json: theme, rules, values, scope, sizes
    rubric TEXT,                -- json from the coach
    calibration TEXT,           -- json: weights, agreement, notes
    summary TEXT                -- json: final jury verdict
);

CREATE TABLE IF NOT EXISTS contest_scores (
    contest_id INTEGER NOT NULL REFERENCES contests(id) ON DELETE CASCADE,
    photo_id INTEGER NOT NULL REFERENCES photos(id) ON DELETE CASCADE,
    local TEXT, local_total REAL,           -- on-device judge
    teacher TEXT, teacher_total REAL,       -- cloud score on the calibration sample
    calibrated REAL,                        -- local score mapped onto the teacher's scale
    final TEXT, final_total REAL, final_rank INTEGER,
    -- which look of the photo each judge saw (Ctx.look_key): empty or NULL is the untouched photo
    local_look TEXT, teacher_look TEXT, final_look TEXT,
    PRIMARY KEY (contest_id, photo_id)
);

CREATE TABLE IF NOT EXISTS submissions (
    contest_id INTEGER NOT NULL REFERENCES contests(id) ON DELETE CASCADE,
    photo_id INTEGER NOT NULL REFERENCES photos(id) ON DELETE CASCADE,
    position INTEGER NOT NULL DEFAULT 0,
    title TEXT, description TEXT,
    questions TEXT,             -- json: [{q, options, a}] asked by the local model, answered by the user
    use_edit INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'draft',   -- draft | sent | passed | failed
    updated_at REAL,
    PRIMARY KEY (contest_id, photo_id)
);

CREATE TABLE IF NOT EXISTS edits (
    photo_id INTEGER PRIMARY KEY REFERENCES photos(id) ON DELETE CASCADE,
    recipe TEXT,                -- json: the current edit, NULL when the photo is untouched
    suggested TEXT,             -- json: the latest suggestion from each source, {"local": ..., "cloud": ...}
    updated_at REAL
);

-- Mentor mode: advice on how to take the next picture better.
CREATE TABLE IF NOT EXISTS coach (
    photo_id INTEGER PRIMARY KEY REFERENCES photos(id) ON DELETE CASCADE,
    advice TEXT,                -- json from the on-device model: what to do differently in front of this scene
    pair TEXT,                  -- json: why another frame of the same scene came out better
    model TEXT,
    updated_at REAL
);

CREATE TABLE IF NOT EXISTS reviews (
    id INTEGER PRIMARY KEY,
    scope TEXT NOT NULL,        -- event | library
    scope_id INTEGER,           -- the event, or NULL for the whole library
    stats TEXT NOT NULL,        -- json: what was measured, with no model involved
    review TEXT,                -- json: the mentor's reading of it
    photo_ids TEXT,             -- json: the photos shown on the contact sheet, in sheet order
    provider TEXT, model TEXT,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS exercises (
    id INTEGER PRIMARY KEY,
    review_id INTEGER REFERENCES reviews(id) ON DELETE SET NULL,
    title TEXT NOT NULL, how TEXT, why TEXT,
    metric TEXT NOT NULL,       -- which measurement shows progress, or 'manual'
    baseline REAL, baseline_n INTEGER,
    since_ts REAL NOT NULL,     -- photos taken after this moment count towards it (same clock as photos.taken_ts)
    status TEXT NOT NULL DEFAULT 'open',    -- open | done | dropped
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS place_questions (
    id INTEGER PRIMARY KEY,
    gkey TEXT NOT NULL,         -- which group of photos: the outing and the spot
    photo_ids TEXT NOT NULL,    -- json: every photo the answer applies to
    shown TEXT,                 -- json: the ones shown with the question
    guess TEXT, near TEXT,      -- the model's description, and the town the position points to
    question TEXT NOT NULL, options TEXT,
    status TEXT NOT NULL DEFAULT 'open',    -- open | answered | skipped
    answer TEXT,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS model_evals (
    id INTEGER PRIMARY KEY,
    created_at REAL NOT NULL,
    data TEXT NOT NULL          -- json: the candidates, the photos, every model's answers, the scores and the advice
);

CREATE TABLE IF NOT EXISTS tone_templates (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL, note TEXT,
    photo_ids TEXT NOT NULL,    -- json: the photos the look was learned from
    recipe TEXT,                -- json: the adjustments of the first of them that was edited here, to copy like a preset
    features TEXT NOT NULL,     -- json: the look, measured
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS tone_uses (
    id INTEGER PRIMARY KEY,
    photo_id INTEGER, template TEXT NOT NULL, category TEXT,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS gear_guides (
    camera TEXT PRIMARY KEY,    -- the body's name as the files record it; one lesson per body, the latest
    data TEXT NOT NULL,         -- json: the lesson
    facts TEXT,                 -- json: what was measured about this body when the lesson was written
    notes TEXT,                 -- what the user added
    provider TEXT, model TEXT,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS plans (
    id INTEGER PRIMARY KEY,
    created_at REAL NOT NULL,
    place TEXT, lat REAL, lon REAL,
    day TEXT NOT NULL,          -- YYYY-MM-DD at the place
    data TEXT NOT NULL          -- json: light timetable, starting settings, shot list, reminders
);

-- A solo exhibition: a fixed number of pictures that belong together, in hanging order.
CREATE TABLE IF NOT EXISTS exhibitions (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    created_at REAL NOT NULL,
    spec TEXT NOT NULL,         -- json: how many works, the frame, the author
    themes TEXT,                -- json: series ideas proposed from the library
    theme TEXT,                 -- json: the one chosen, with its ranked candidates
    curation TEXT,              -- json: the curator's reading: title, statement, chapters, weak links, gaps
    profile TEXT,               -- json: interview answers, biography and statement for the poster
    packages TEXT               -- json: log of packages built
);

CREATE TABLE IF NOT EXISTS exhibition_works (
    exhibition_id INTEGER NOT NULL REFERENCES exhibitions(id) ON DELETE CASCADE,
    photo_id INTEGER NOT NULL REFERENCES photos(id) ON DELETE CASCADE,
    role TEXT NOT NULL DEFAULT 'work',      -- work | reserve
    chapter INTEGER NOT NULL DEFAULT 0,     -- index into the curation's chapters
    position INTEGER NOT NULL DEFAULT 0,    -- hanging order among the works
    title TEXT, description TEXT,
    questions TEXT,             -- json: [{q, options, a}] asked by the local model, answered by the user
    why TEXT,                   -- the curator's reason for choosing it
    use_edit INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (exhibition_id, photo_id)
);

-- A seminar: the on-device model and one or more external models critique the same photos twice.
CREATE TABLE IF NOT EXISTS seminars (
    id INTEGER PRIMARY KEY,
    created_at REAL NOT NULL,
    photo_ids TEXT NOT NULL,    -- json
    data TEXT NOT NULL,         -- json: every critique, the teachers, the agreement figures, the advice
    provider TEXT, model TEXT,  -- the teacher who wrote the advice
    local_model TEXT,
    tokens INTEGER NOT NULL DEFAULT 0
);

-- The masters collection: admired work by others, with what experts said about it, to study from.
CREATE TABLE IF NOT EXISTS masters (
    id INTEGER PRIMARY KEY,
    created_at REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'candidate',   -- candidate | kept | rejected
    kind TEXT NOT NULL,         -- image: a freely licensed picture, kept with its file | link: a page elsewhere, address only
    url TEXT NOT NULL UNIQUE,
    title TEXT, author TEXT, source TEXT, year TEXT,
    theme TEXT,                 -- which of the user's themes it was found for
    license TEXT, attribution TEXT,
    image TEXT,                 -- file name under <home>/masters, for kind=image
    commentary TEXT,            -- json: {summary, quote, quote_by, raw}
    lessons TEXT,               -- json: [{text, when, when_en}], what there is to learn from it
    why TEXT,                   -- how it relates to the user's own photos
    verified INTEGER,           -- 1 the page answered, 0 it did not, NULL it could not be checked
    studied INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS master_studies (
    id INTEGER PRIMARY KEY,
    created_at REAL NOT NULL,
    master_ids TEXT NOT NULL,   -- json
    data TEXT NOT NULL          -- json: what the on-device model said, what it added to its notebook, the check afterwards
);

-- A retouching seminar: the on-device model and external models each edit the same photos, and the
-- versions are judged blind against the original.
CREATE TABLE IF NOT EXISTS retouch_sessions (
    id INTEGER PRIMARY KEY,
    created_at REAL NOT NULL,
    photo_ids TEXT NOT NULL,    -- json
    data TEXT NOT NULL,         -- json: every version and its scores, the teachers, the advice
    provider TEXT, model TEXT,  -- the teacher who wrote the advice
    local_model TEXT,
    tokens INTEGER NOT NULL DEFAULT 0
);

-- What the on-device model has learned about judging, one row per version. Only one is active.
CREATE TABLE IF NOT EXISTS knowledge (
    id INTEGER PRIMARY KEY,
    created_at REAL NOT NULL,
    seminar_id INTEGER,
    rules TEXT NOT NULL,        -- json: the whole library at this version, [{id, text, when, when_en, from, at, pin}]
    reflection TEXT,
    source TEXT,                -- seminar | teacher | user
    active INTEGER NOT NULL DEFAULT 0,
    kind TEXT NOT NULL DEFAULT 'judge'   -- judge | retouch: one library for each skill
);

-- Faces found on the device (YuNet), with a 128-number signature (SFace) for telling people apart.
-- Boxes are fractions of the upright picture. Nothing about a face ever leaves the computer.
CREATE TABLE IF NOT EXISTS faces (
    id INTEGER PRIMARY KEY,
    photo_id INTEGER NOT NULL REFERENCES photos(id) ON DELETE CASCADE,
    x REAL, y REAL, w REAL, h REAL,
    score REAL,
    px INTEGER,                 -- width of the face in pixels on the 1600 px preview
    sharp REAL,                 -- detail on the face itself: a soft face spoils a portrait however sharp the rest is
    emb BLOB,                   -- float32 x 128; NULL when the face is too small to tell who it is
    person_id INTEGER REFERENCES people(id) ON DELETE SET NULL,
    by_user INTEGER NOT NULL DEFAULT 0,     -- the user put it there: never moved by clustering
    not_people TEXT             -- json: people the user said this is not
);
CREATE INDEX IF NOT EXISTS faces_photo ON faces(photo_id);
CREATE INDEX IF NOT EXISTS faces_person ON faces(person_id);
CREATE TABLE IF NOT EXISTS face_scans (
    photo_id INTEGER PRIMARY KEY REFERENCES photos(id) ON DELETE CASCADE,
    at REAL NOT NULL, found INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS people (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL DEFAULT '',          -- '' until the user names them
    hidden INTEGER NOT NULL DEFAULT 0,      -- strangers, staff: not someone the album has to cover
    created_at REAL NOT NULL
);

-- A gathering shared with the friends who were there: chosen from one or more events.
CREATE TABLE IF NOT EXISTS parties (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    created_at REAL NOT NULL,
    event_ids TEXT NOT NULL,    -- json
    spec TEXT NOT NULL,         -- json: how many photos, output size, words
    segments TEXT,              -- json: [{start, end, title}] the parts of the evening
    words TEXT,                 -- json: the group message and a line per part
    packages TEXT               -- json: log of folders made
);
CREATE TABLE IF NOT EXISTS cleanup (
    photo_id INTEGER PRIMARY KEY REFERENCES photos(id) ON DELETE CASCADE,
    reasons TEXT,               -- json: [{k, level: sure | doubt, detail}] from the measurements
    protect INTEGER NOT NULL DEFAULT 0,     -- the sharpest frame of its burst: never ticked by the program
    model TEXT,                 -- json: the on-device model's verdict {delete, problems, intended, why}
    model_name TEXT,
    sel INTEGER,                -- 1 | 0: the user ticked or unticked it; NULL: the program's choice
    at REAL
);

CREATE TABLE IF NOT EXISTS party_photos (
    party_id INTEGER NOT NULL REFERENCES parties(id) ON DELETE CASCADE,
    photo_id INTEGER NOT NULL REFERENCES photos(id) ON DELETE CASCADE,
    look TEXT,                  -- json: the on-device model's reading as a photo to share
    look_model TEXT,
    auto INTEGER NOT NULL DEFAULT 0,        -- chosen by the program
    why TEXT,                   -- why the program chose it
    mine TEXT,                  -- keep | drop: the user's word, which always wins
    PRIMARY KEY (party_id, photo_id)
);

CREATE TABLE IF NOT EXISTS cloud_calls (
    id INTEGER PRIMARY KEY,
    ts REAL NOT NULL,
    provider TEXT NOT NULL, model TEXT NOT NULL,
    purpose TEXT NOT NULL,
    contest_id INTEGER,
    images INTEGER NOT NULL DEFAULT 0,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    seconds REAL NOT NULL DEFAULT 0
);
"""


MIGRATIONS = {
    "photos": {
        "tz_offset": "INTEGER",                   # minutes east of UTC, when the camera recorded it
        "place_desc": "TEXT",                     # where it was taken, in words: the model's or the photographer's
        "place_by": "TEXT",                       # model | user; what the user wrote is never overwritten
        "place_sure": "TEXT",                     # high | medium | low, how sure the model was of the exact spot
        "vlm_kb": "TEXT",                         # fingerprint of the notebook rules the annotation was made with; NULL or '' is none
        "sun_elev": "REAL",                       # degrees above the horizon at capture
        "light": "TEXT",                          # night | blue | golden | day
        "meta_v": "INTEGER NOT NULL DEFAULT 0",   # which version of the EXIF reader filled this row
        "taste": "REAL",                          # 0-100: how much it resembles what the user picks
        # how the picture was taken, for shooting advice
        "shutter_s": "REAL",                      # exposure time in seconds
        "focal35": "REAL",                        # 35 mm equivalent focal length, when the camera recorded it
        "exp_program": "TEXT",                    # manual | aperture | shutter | program | auto
        "exp_bias": "REAL",                       # exposure compensation in EV
        "metering": "TEXT", "flash": "INTEGER", "wb": "TEXT",
        "heading": "REAL",                        # compass direction the camera pointed, degrees from north
        "tilt": "REAL",                           # measured lean of the horizon in degrees; NULL until measured
    },
    "knowledge": {"kind": "TEXT NOT NULL DEFAULT 'judge'", "model": "TEXT"},  # model: the on-device model in use when the version was written
    "contest_scores": {"triage": "TEXT", "local_look": "TEXT", "teacher_look": "TEXT", "final_look": "TEXT"},         # json: what the external model said on the contact sheet
    "contests": {"submission": "TEXT"},           # json: packaging settings and a log of packages built
    "exhibition_works": {"layout": "TEXT"},       # photobook: fit | full | spread; NULL lets the page decide
    "cloud_calls": {"photos": "INTEGER NOT NULL DEFAULT 0"},  # photos shown, counting each tile of a contact sheet
    "party_photos": {"ts": "REAL"},               # capture time with the camera's fraction of a second (race days, sport.py)
}


class DB:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self.conn.executescript(SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        """Adds columns introduced after a library was first created. Existing data is kept."""
        for table, cols in MIGRATIONS.items():
            have = {r["name"] for r in self.conn.execute(f"PRAGMA table_info({table})")}
            for name, decl in cols.items():
                if name not in have:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")

    @property
    def conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "conn", None)
        if c is None:
            c = sqlite3.connect(self.path, timeout=30, isolation_level=None)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=NORMAL")
            c.execute("PRAGMA foreign_keys=ON")
            self._local.conn = c
        return c

    @contextmanager
    def tx(self):
        c = self.conn
        c.execute("BEGIN IMMEDIATE")
        try:
            yield c
        except BaseException:
            c.execute("ROLLBACK")
            raise
        else:
            c.execute("COMMIT")

    def all(self, sql: str, params=()) -> list[sqlite3.Row]:
        return self.conn.execute(sql, params).fetchall()

    def one(self, sql: str, params=()) -> sqlite3.Row | None:
        return self.conn.execute(sql, params).fetchone()

    def val(self, sql: str, params=()):
        r = self.conn.execute(sql, params).fetchone()
        return r[0] if r else None

    def run(self, sql: str, params=()) -> sqlite3.Cursor:
        return self.conn.execute(sql, params)

    def many(self, sql: str, rows) -> None:
        with self.tx() as c:
            c.executemany(sql, rows)

    # ------------------------------------------------------------ embeddings

    def put_embeddings(self, model: str, items: list[tuple[int, np.ndarray]]) -> None:
        self.many(
            "INSERT OR REPLACE INTO embeddings(photo_id, model, vec) VALUES (?,?,?)",
            [(pid, model, np.asarray(v, dtype=np.float16).tobytes()) for pid, v in items],
        )

    def load_embeddings(self, model: str, ids: list[int] | None = None) -> tuple[np.ndarray, np.ndarray]:
        """Returns (ids, matrix) for every stored vector of `model`, L2-normalised."""
        rows = self.all("SELECT photo_id, vec FROM embeddings WHERE model=? ORDER BY photo_id", (model,))
        if ids is not None:
            want = set(ids)
            rows = [r for r in rows if r["photo_id"] in want]
        if not rows:
            return np.zeros(0, dtype=np.int64), np.zeros((0, 0), dtype=np.float32)
        out_ids = np.array([r["photo_id"] for r in rows], dtype=np.int64)
        mat = np.stack([np.frombuffer(r["vec"], dtype=np.float16) for r in rows]).astype(np.float32)
        mat /= np.linalg.norm(mat, axis=1, keepdims=True) + 1e-9
        return out_ids, mat


JSON_COLS = {"flags", "tags", "vlm", "category_top"}


def photo_dict(row: sqlite3.Row, full: bool = False) -> dict:
    d = dict(row)
    for k in JSON_COLS & d.keys():
        if d[k]:
            try:
                d[k] = json.loads(d[k])
            except Exception:
                d[k] = None
    if not full:
        d.pop("vlm", None)
    return d
