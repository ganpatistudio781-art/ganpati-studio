"""Copy a local studio database into an empty PostgreSQL studio."""
import argparse
import json
from pathlib import Path
import shutil
import sqlite3

import numpy as np

from . import database, object_store


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, required=True, help="Existing local data directory")
    args = parser.parse_args()
    if not database.POSTGRES:
        raise SystemExit("Set STUDIO_DATABASE_URL to the destination PostgreSQL database first.")
    source = args.source.resolve()
    if not (source / "studio.sqlite3").is_file():
        raise SystemExit("The source directory has no studio.sqlite3.")
    from .main import db, init, DATA
    init()
    local = sqlite3.connect(source / "studio.sqlite3")
    local.row_factory = sqlite3.Row
    try:
        with db() as target:
            if target.execute("SELECT COUNT(*) FROM events").fetchone()[0]:
                raise SystemExit("The destination already contains albums. Use an empty destination.")
            tables = {r[0] for r in local.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for row in local.execute("SELECT id,name,date,description,created FROM events"):
                target.execute("INSERT INTO events VALUES (?,?,?,?,?)", tuple(row))
            photo_ids = set()
            for row in local.execute("SELECT id,event_id,name,ext,size,status,error,created FROM photos WHERE status!='uploading'"):
                values = list(row)
                if values[5] == "processing":
                    values[5] = "queued"
                target.execute("INSERT INTO photos VALUES (?,?,?,?,?,?,?,?)", values)
                photo_ids.add(row["id"])
                folder = source / row["event_id"]
                for filename in (row["id"] + row["ext"], row["id"] + ".thumb.jpg"):
                    src = folder / filename
                    if not src.is_file():
                        continue
                    dest = DATA / row["event_id"] / filename
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    if src.resolve() != dest.resolve() and not dest.exists():
                        shutil.copy2(src, dest)
                    object_store.publish(dest)
            for row in local.execute("SELECT photo_id,event_id,vector FROM faces"):
                if row["photo_id"] not in photo_ids:
                    continue
                vector = np.frombuffer(row["vector"], dtype="<f4")
                target.execute("INSERT INTO faces(photo_id,event_id,vector,embedding) VALUES (?,?,?,?::vector)",
                               (row["photo_id"], row["event_id"], bytes(row["vector"]), json.dumps(vector.tolist())))
            for table, columns in [
                ("album_details", "event_id,client,title,branding,cover_id"),
                ("studio_favourites", "photo_id"),
                ("photo_hashes", "event_id,digest,photo_id"),
            ]:
                if table not in tables:
                    continue
                placeholders = ",".join("?" for _ in columns.split(","))
                for row in local.execute(f"SELECT {columns} FROM {table}"):
                    target.execute(f"INSERT INTO {table}({columns}) VALUES ({placeholders}) ON CONFLICT DO NOTHING", tuple(row))
        print("Local studio records copied to PostgreSQL.")
    finally:
        local.close()


if __name__ == "__main__":
    main()
