CREATE EXTENSION IF NOT EXISTS vector;
CREATE TABLE IF NOT EXISTS events (
 id TEXT PRIMARY KEY, name TEXT NOT NULL, date TEXT NOT NULL,
 description TEXT NOT NULL, created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS photos (
 id TEXT PRIMARY KEY, event_id TEXT NOT NULL, name TEXT NOT NULL,
 ext TEXT NOT NULL, size BIGINT NOT NULL, status TEXT NOT NULL,
 error TEXT, created TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS photo_event ON photos(event_id, created);
CREATE INDEX IF NOT EXISTS photo_status ON photos(status);
CREATE TABLE IF NOT EXISTS faces (
 photo_id TEXT NOT NULL, event_id TEXT NOT NULL, vector BYTEA NOT NULL,
 embedding vector(128) NOT NULL
);
CREATE INDEX IF NOT EXISTS face_event ON faces(event_id);
CREATE INDEX IF NOT EXISTS face_photo ON faces(photo_id);
CREATE INDEX IF NOT EXISTS face_embedding ON faces USING hnsw (embedding vector_cosine_ops);
CREATE TABLE IF NOT EXISTS job_leases (
 photo_id TEXT PRIMARY KEY, expires DOUBLE PRECISION NOT NULL
);
