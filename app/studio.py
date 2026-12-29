"""Album presentation metadata and studio favourites."""
from fastapi import HTTPException
from pydantic import BaseModel, Field


class AlbumDetails(BaseModel):
    client: str = Field(min_length=1, max_length=120)
    title: str = Field(min_length=1, max_length=120)
    date: str = Field(min_length=1, max_length=10)
    description: str = Field(default="", max_length=1000)
    branding: str = Field(default="", max_length=120)


class CoverInput(BaseModel):
    photo_id: str | None = None


def register(app, db, create_event, event_exists, EventInput):
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS album_details (
          event_id TEXT PRIMARY KEY, client TEXT NOT NULL, title TEXT NOT NULL,
          branding TEXT NOT NULL DEFAULT '', cover_id TEXT);
        CREATE TABLE IF NOT EXISTS studio_favourites (photo_id TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS photo_hashes (
          event_id TEXT NOT NULL, digest TEXT NOT NULL, photo_id TEXT NOT NULL,
          PRIMARY KEY(event_id,digest));
        """)

    @app.get("/api/studio/albums")
    def albums():
        with db() as c:
            rows = c.execute("""
            SELECT e.*, COALESCE(d.client,e.name) AS client,
              COALESCE(d.title,e.name) AS title, COALESCE(d.branding,'') AS branding,
              d.cover_id,
              COUNT(p.id) AS photo_count, COALESCE(SUM(p.size),0) AS bytes,
              COALESCE(SUM(CASE WHEN p.status='ready' THEN 1 ELSE 0 END),0) AS ready,
              COALESCE(SUM(CASE WHEN p.status IN ('queued','processing') THEN 1 ELSE 0 END),0) AS pending,
              COALESCE(SUM(CASE WHEN p.status='failed' THEN 1 ELSE 0 END),0) AS failed
            FROM events e LEFT JOIN album_details d ON d.event_id=e.id
            LEFT JOIN photos p ON p.event_id=e.id AND p.status!='uploading'
            GROUP BY e.id ORDER BY e.created DESC
            """).fetchall()
        return [dict(r) for r in rows]

    @app.post("/api/studio/albums", status_code=201)
    def add_album(body: AlbumDetails):
        if not body.client.strip() or not body.title.strip():
            raise HTTPException(400, "Client and event title are required")
        event = create_event(EventInput(name=body.title, date=body.date, description=body.description))
        with db() as c:
            c.execute("INSERT INTO album_details(event_id,client,title,branding) VALUES (?,?,?,?)",
                      (event["id"], body.client.strip(), body.title.strip(), body.branding))
        return event

    @app.put("/api/studio/albums/{event_id}")
    def update_album(event_id: str, body: AlbumDetails):
        event_exists(event_id)
        with db() as c:
            c.execute("UPDATE events SET name=?,date=?,description=? WHERE id=?",
                      (body.title, body.date, body.description, event_id))
            c.execute("""INSERT INTO album_details(event_id,client,title,branding) VALUES (?,?,?,?)
                      ON CONFLICT(event_id) DO UPDATE SET client=excluded.client,
                      title=excluded.title,branding=excluded.branding""",
                      (event_id, body.client, body.title, body.branding))
        return {"updated": True}

    @app.put("/api/studio/albums/{event_id}/cover")
    def set_cover(event_id: str, body: CoverInput):
        event = event_exists(event_id)
        with db() as c:
            if body.photo_id and not c.execute("SELECT 1 FROM photos WHERE id=? AND event_id=?",
                                              (body.photo_id,event_id)).fetchone():
                raise HTTPException(404, "Photo not found in this album")
            c.execute("""INSERT INTO album_details(event_id,client,title,cover_id) VALUES (?,?,?,?)
                      ON CONFLICT(event_id) DO UPDATE SET cover_id=excluded.cover_id""",
                      (event_id,event["name"],event["name"],body.photo_id))
        return {"updated": True}

    @app.get("/api/events/{event_id}/presentation")
    def presentation(event_id: str):
        event = event_exists(event_id)
        with db() as c:
            details = c.execute("SELECT title,branding,cover_id FROM album_details WHERE event_id=?",
                                (event_id,)).fetchone()
        return {**event, **(dict(details) if details else {})}

    @app.get("/api/studio/favourites")
    def favourites():
        with db() as c:
            return [r[0] for r in c.execute("SELECT f.photo_id FROM studio_favourites f JOIN photos p ON p.id=f.photo_id")]

    @app.put("/api/studio/favourites/{photo_id}")
    def add_favourite(photo_id: str):
        with db() as c:
            if not c.execute("SELECT 1 FROM photos WHERE id=?", (photo_id,)).fetchone():
                raise HTTPException(404, "Photo not found")
            c.execute("INSERT OR IGNORE INTO studio_favourites VALUES (?)", (photo_id,))
        return {"ok": True}

    @app.delete("/api/studio/favourites/{photo_id}")
    def remove_favourite(photo_id: str):
        with db() as c:
            c.execute("DELETE FROM studio_favourites WHERE photo_id=?", (photo_id,))
        return {"ok": True}
