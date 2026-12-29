"""Local event photo workspace. Run on loopback only."""
from contextlib import contextmanager, asynccontextmanager
from pathlib import Path
from datetime import datetime, timezone
from threading import Thread, Event, Lock
from uuid import uuid4
from io import BytesIO
import os
import json
import shutil
import time
import logging
import hashlib

import cv2
import numpy as np
from PIL import Image, ImageOps
import qrcode
from fastapi import FastAPI, HTTPException, UploadFile, File, Request
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from .vision import FaceEngine
from . import database, jobs, object_store

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
DATA.mkdir(exist_ok=True)
DB = DATA / "studio.sqlite3"
STOP = Event()
SEARCH_LOCK = Lock()
SEARCH_ENGINE = None
log = logging.getLogger("studio")


def now():
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def db():
    with database.connect(DB) as conn:
        yield conn


def init():
    with db() as c:
        database.migrate_postgres(c)
        if database.POSTGRES:
            recover_jobs(c)
            return
        c.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS events (
          id TEXT PRIMARY KEY, name TEXT NOT NULL, date TEXT NOT NULL,
          description TEXT NOT NULL, created TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS photos (
          id TEXT PRIMARY KEY, event_id TEXT NOT NULL, name TEXT NOT NULL,
          ext TEXT NOT NULL, size INTEGER NOT NULL, status TEXT NOT NULL,
          error TEXT, created TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS photo_event ON photos(event_id, created);
        CREATE INDEX IF NOT EXISTS photo_status ON photos(status);
        CREATE TABLE IF NOT EXISTS faces (
          photo_id TEXT NOT NULL, event_id TEXT NOT NULL, vector BLOB NOT NULL);
        CREATE INDEX IF NOT EXISTS face_event ON faces(event_id);
        CREATE INDEX IF NOT EXISTS face_photo ON faces(photo_id);
        CREATE TABLE IF NOT EXISTS job_leases (
          photo_id TEXT PRIMARY KEY, expires DOUBLE PRECISION NOT NULL);
        """)
        recover_jobs(c)


def recover_jobs(c):
    c.execute("""UPDATE photos SET status='queued' WHERE status='processing'
                 AND id NOT IN (SELECT photo_id FROM job_leases)""")
    c.execute("""UPDATE photos SET status='queued' WHERE status='processing'
                 AND id IN (SELECT photo_id FROM job_leases WHERE expires<?)""", (time.time(),))
    c.execute("DELETE FROM job_leases WHERE expires<?", (time.time(),))


def event_exists(event_id):
    with db() as c:
        row = c.execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Event not found")
    return dict(row)


def photo_row(photo_id):
    with db() as c:
        row = c.execute("SELECT * FROM photos WHERE id=?", (photo_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Photo not found")
    return dict(row)


def original(row):
    return DATA / row["event_id"] / (row["id"] + row["ext"])


def thumbnail(row):
    return DATA / row["event_id"] / (row["id"] + ".thumb.jpg")


def decode_image(source):
    with Image.open(source) as im:
        im = ImageOps.exif_transpose(im).convert("RGB")
        return im.copy()


def process_jobs():
    engine = None
    while not STOP.is_set():
        with db() as c:
            if not database.POSTGRES:
                c.execute("BEGIN IMMEDIATE")
            recover_jobs(c)
            suffix = " FOR UPDATE SKIP LOCKED" if database.POSTGRES else ""
            row = c.execute("SELECT * FROM photos WHERE status='queued' ORDER BY created LIMIT 1" + suffix).fetchone()
            if row:
                c.execute("UPDATE photos SET status='processing' WHERE id=?", (row["id"],))
                c.execute("INSERT INTO job_leases VALUES (?,?)", (row["id"], time.time() + 3600))
        if not row:
            jobs.wait(STOP)
            continue
        row = dict(row)
        try:
            if engine is None:
                engine = FaceEngine()
            im = decode_image(object_store.materialize(original(row)))
            small = im.copy()
            small.thumbnail((640, 640))
            small.save(thumbnail(row), "JPEG", quality=82)
            object_store.publish(thumbnail(row))
            vectors = engine.faces(cv2.cvtColor(np.asarray(im), cv2.COLOR_RGB2BGR))
            with db() as c:
                exists = c.execute("SELECT 1 FROM photos WHERE id=?", (row["id"],)).fetchone()
                if exists:
                    c.execute("DELETE FROM faces WHERE photo_id=?", (row["id"],))
                    if database.POSTGRES:
                        c.executemany("INSERT INTO faces(photo_id,event_id,vector,embedding) VALUES (?,?,?,?::vector)",
                                      [(row["id"], row["event_id"], v.astype("<f4").tobytes(), json.dumps(v.tolist())) for v in vectors])
                    else:
                        c.executemany("INSERT INTO faces VALUES (?,?,?)",
                                      [(row["id"], row["event_id"], v.astype("<f4").tobytes()) for v in vectors])
                    c.execute("UPDATE photos SET status='ready', error=NULL WHERE id=?", (row["id"],))
        except Exception as exc:
            log.exception("Photo processing failed")
            with db() as c:
                c.execute("UPDATE photos SET status='failed', error=? WHERE id=?", (str(exc)[:300], row["id"]))
        finally:
            with db() as c:
                c.execute("DELETE FROM job_leases WHERE photo_id=?", (row["id"],))


@asynccontextmanager
async def lifespan(app):
    init()
    STOP.clear()
    worker = None
    if os.environ.get("STUDIO_WORKER_MODE") != "external":
        worker = Thread(target=process_jobs, daemon=True)
        worker.start()
    yield
    STOP.set()
    if worker:
        worker.join(timeout=10)


app = FastAPI(title="GANPATI STUDIO", lifespan=lifespan)


@app.get("/guest/{event_id}", include_in_schema=False)
def guest_page(event_id: str):
    event_exists(event_id)
    return FileResponse((ROOT / "webdist" / "index.html") if (ROOT / "webdist" / "index.html").exists() else (ROOT / "static" / "index.html"))


class EventInput(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    date: str = Field(min_length=1, max_length=10)
    description: str = Field(default="", max_length=1000)


@app.get("/api/events")
def events():
    with db() as c:
        rows = c.execute("""
        SELECT e.*, COUNT(p.id) AS photo_count, COALESCE(SUM(p.size),0) AS bytes,
          SUM(CASE WHEN p.status='ready' THEN 1 ELSE 0 END) AS ready,
          SUM(CASE WHEN p.status IN ('queued','processing') THEN 1 ELSE 0 END) AS pending,
          SUM(CASE WHEN p.status='failed' THEN 1 ELSE 0 END) AS failed
        FROM events e LEFT JOIN photos p ON e.id=p.event_id
        GROUP BY e.id ORDER BY e.created DESC
        """).fetchall()
    return [dict(r) for r in rows]


@app.post("/api/events", status_code=201)
def create_event(body: EventInput):
    name = body.name.strip()
    if not name:
        raise HTTPException(400, "Enter an event name")
    event_id = uuid4().hex
    (DATA / event_id).mkdir()
    with db() as c:
        c.execute("INSERT INTO events VALUES (?,?,?,?,?)",
                  (event_id, name, body.date, body.description, now()))
    return event_exists(event_id)


@app.get("/api/events/{event_id}")
def get_event(event_id: str):
    return event_exists(event_id)


@app.delete("/api/events/{event_id}")
def delete_event(event_id: str):
    event_exists(event_id)
    with db() as c:
        c.execute("DELETE FROM photo_hashes WHERE event_id=?", (event_id,))
        c.execute("DELETE FROM studio_favourites WHERE photo_id IN (SELECT id FROM photos WHERE event_id=?)", (event_id,))
        c.execute("DELETE FROM album_details WHERE event_id=?", (event_id,))
        c.execute("DELETE FROM faces WHERE event_id=?", (event_id,))
        c.execute("DELETE FROM photos WHERE event_id=?", (event_id,))
        c.execute("DELETE FROM events WHERE id=?", (event_id,))
    object_store.remove_album(event_id)
    shutil.rmtree(DATA / event_id, ignore_errors=True)
    return {"deleted": True}


@app.post("/api/events/{event_id}/uploads")
def start_upload(event_id: str, body: dict):
    event_exists(event_id)
    name = str(body.get("name", "photo"))[:255]
    ext = Path(name).suffix.lower()
    if ext not in (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"):
        raise HTTPException(400, "Unsupported image format")
    upload_id = uuid4().hex
    folder = DATA / event_id
    (folder / (upload_id + ".part")).touch()
    with db() as c:
        c.execute("INSERT INTO photos VALUES (?,?,?,?,?,?,?,?)",
                  (upload_id, event_id, name, ext, 0, "uploading", None, now()))
    return {"id": upload_id, "offset": 0}


@app.get("/api/uploads/{photo_id}")
def upload_offset(photo_id: str):
    row = photo_row(photo_id)
    part = DATA / row["event_id"] / (photo_id + ".part")
    return {"offset": part.stat().st_size if part.exists() else row["size"], "status": row["status"]}


@app.put("/api/uploads/{photo_id}")
def upload_chunk(photo_id: str, offset: int, chunk: bytes = __import__("fastapi").Body(media_type="application/octet-stream")):
    row = photo_row(photo_id)
    if row["status"] != "uploading":
        raise HTTPException(409, "Upload already finished")
    part = DATA / row["event_id"] / (photo_id + ".part")
    if part.stat().st_size != offset:
        raise HTTPException(409, "Upload offset changed")
    if len(chunk) > 4 * 1024 * 1024:
        raise HTTPException(413, "Chunk too large")
    with part.open("ab") as f:
        f.write(chunk)
    return {"offset": part.stat().st_size}


@app.post("/api/uploads/{photo_id}/finish")
def finish_upload(photo_id: str):
    row = photo_row(photo_id)
    if row["status"] != "uploading":
        raise HTTPException(409, "Upload already finished")
    part = DATA / row["event_id"] / (photo_id + ".part")
    try:
        with Image.open(part) as im:
            im.verify()
    except Exception:
        raise HTTPException(400, "File is not a readable image")
    digest = hashlib.sha256()
    with part.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    with db() as c:
        inserted = c.execute("INSERT OR IGNORE INTO photo_hashes VALUES (?,?,?)",
                             (row["event_id"], digest.hexdigest(), photo_id)).rowcount
        if not inserted:
            c.execute("DELETE FROM photos WHERE id=?", (photo_id,))
    if not inserted:
        part.unlink(missing_ok=True)
        return {"status": "duplicate"}
    size = part.stat().st_size
    part.rename(original(row))
    try:
        object_store.publish(original(row))
    except Exception:
        original(row).rename(part)
        with db() as c:
            c.execute("DELETE FROM photo_hashes WHERE photo_id=?", (photo_id,))
        raise
    with db() as c:
        c.execute("UPDATE photos SET size=?,status='queued' WHERE id=?", (size, photo_id))
    jobs.notify()
    return {"status": "queued"}


@app.get("/api/events/{event_id}/photos")
def list_photos(event_id: str, offset: int = 0, limit: int = 48):
    event_exists(event_id)
    limit = min(100, max(1, limit))
    with db() as c:
        rows = c.execute("SELECT id,name,size,status,error FROM photos WHERE event_id=? AND status!='uploading' ORDER BY created DESC LIMIT ? OFFSET ?",
                         (event_id, limit, max(0, offset))).fetchall()
        total = c.execute("SELECT COUNT(*) FROM photos WHERE event_id=? AND status!='uploading'", (event_id,)).fetchone()[0]
    return {"items": [dict(r) for r in rows], "total": total}


@app.get("/api/photos/{photo_id}/image")
def image_file(photo_id: str, thumb: bool = True):
    row = photo_row(photo_id)
    path = thumbnail(row) if thumb else original(row)
    if not path.exists():
        try:
            object_store.materialize(path)
        except Exception:
            raise HTTPException(404, "Image not available")
    if not path.exists():
        raise HTTPException(404, "Image not available")
    return FileResponse(path, filename=None if thumb else row["name"])


@app.delete("/api/photos/{photo_id}")
def delete_photo(photo_id: str):
    row = photo_row(photo_id)
    with db() as c:
        c.execute("DELETE FROM photo_hashes WHERE photo_id=?", (photo_id,))
        c.execute("DELETE FROM studio_favourites WHERE photo_id=?", (photo_id,))
        c.execute("UPDATE album_details SET cover_id=NULL WHERE cover_id=?", (photo_id,))
        c.execute("DELETE FROM faces WHERE photo_id=?", (photo_id,))
        c.execute("DELETE FROM photos WHERE id=?", (photo_id,))
    for path in (original(row), thumbnail(row)):
        object_store.remove(path)
        path.unlink(missing_ok=True)
    (DATA / row["event_id"] / (photo_id + ".part")).unlink(missing_ok=True)
    return {"deleted": True}


@app.post("/api/photos/{photo_id}/retry")
def retry_photo(photo_id: str):
    photo_row(photo_id)
    with db() as c:
        c.execute("UPDATE photos SET status='queued',error=NULL WHERE id=? AND status='failed'", (photo_id,))
    jobs.notify()
    return {"queued": True}


@app.get("/api/events/{event_id}/qr")
def qr(event_id: str, request: Request):
    event_exists(event_id)
    url = str(request.base_url).rstrip("/") + "/guest/" + event_id
    out = BytesIO()
    code = qrcode.QRCode(box_size=24, border=4)
    code.add_data(url)
    code.make(fit=True)
    code.make_image(fill_color="black", back_color="white").save(out, format="PNG")
    return Response(out.getvalue(), media_type="image/png")


@app.post("/api/events/{event_id}/match")
def match(event_id: str, consent: bool = False, selfie: UploadFile = File(...), offset: int = 0, limit: int = 48):
    event_exists(event_id)
    if not consent:
        raise HTTPException(400, "Consent is required")
    global SEARCH_ENGINE
    try:
        im = decode_image(selfie.file)
    except Exception:
        raise HTTPException(400, "Please provide a readable image")
    with SEARCH_LOCK:
        if SEARCH_ENGINE is None:
            SEARCH_ENGINE = FaceEngine()
        vectors = SEARCH_ENGINE.selfie_faces(cv2.cvtColor(np.asarray(im), cv2.COLOR_RGB2BGR))
    if not vectors:
        raise HTTPException(422, "Face detect nahi hua. Achhi light mein seedha, clear selfie choose karo.")
    if len(vectors) > 1:
        raise HTTPException(422, "Photo mein ek se zyada faces mile. Sirf apna clear selfie choose karo.")
    threshold = float(os.environ.get("STUDIO_MATCH_THRESHOLD", "0.363"))
    if not -1 <= threshold <= 1:
        raise ValueError("STUDIO_MATCH_THRESHOLD must be between -1 and 1")
    if database.POSTGRES:
        query = json.dumps(vectors[0].tolist())
        with db() as c:
            rows = c.execute("""SELECT photo_id, MAX(1 - (embedding <=> ?::vector)) AS score
                                FROM faces WHERE event_id=? AND (embedding <=> ?::vector)<=?
                                GROUP BY photo_id ORDER BY score DESC, photo_id""",
                             (query, event_id, query, 1-threshold)).fetchall()
        start = max(0, offset)
        return {"ids": [r["photo_id"] for r in rows[start:start+min(100,max(1,limit))]], "total": len(rows)}
    scores = {}
    with db() as c:
        cursor = c.execute("SELECT photo_id,vector FROM faces WHERE event_id=?", (event_id,))
        while batch := cursor.fetchmany(512):
            matrix = np.stack([np.frombuffer(r["vector"], dtype="<f4") for r in batch])
            sims = matrix @ vectors[0]
            for r, score in zip(batch, sims):
                if score >= threshold:
                    scores[r["photo_id"]] = max(scores.get(r["photo_id"], 0), float(score))
    ordered = sorted(scores, key=scores.get, reverse=True)
    limit = min(100, max(1, limit))
    return {"ids": ordered[max(0, offset):max(0, offset)+limit], "total": len(ordered)}


from .studio import register as register_studio
register_studio(app, db, create_event, event_exists, EventInput)

if (ROOT / "webdist").exists():
    app.mount("/studio", StaticFiles(directory=ROOT / "webdist", html=True), name="studio")

@app.get("/", include_in_schema=False)
def studio_home():
    if (ROOT / "webdist" / "index.html").exists():
        from fastapi.responses import RedirectResponse
        return RedirectResponse("/studio/")
    return FileResponse(ROOT / "static" / "index.html")

app.mount("/", StaticFiles(directory=ROOT / "static", html=True), name="static")
