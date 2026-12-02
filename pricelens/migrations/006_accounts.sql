-- Layer 6: accounts, sessions, follows; split-bill people and receipts/groups linked to accounts.
CREATE TABLE IF NOT EXISTS users (
  id             INTEGER PRIMARY KEY,
  username       TEXT NOT NULL UNIQUE COLLATE NOCASE,   -- a-z, 0-9, _ ; shown as @username
  display_name   TEXT NOT NULL,
  password_hash  TEXT NOT NULL,                         -- scrypt$n$r$p$salt$hash; "!" = can't log in (demo users)
  bio            TEXT NOT NULL DEFAULT '',
  etransfer      TEXT,                                  -- email or phone for Interac e-Transfer; never sent to a model
  avatar_sha256  TEXT,                                  -- data/avatars/<sha>.jpg, re-encoded 256x256, no metadata
  created_at     TEXT NOT NULL DEFAULT (datetime('now'))
);

-- The cookie carries a random token; only its SHA-256 is stored, so a copy of the database can't log anyone in.
CREATE TABLE IF NOT EXISTS sessions (
  token_sha256  TEXT PRIMARY KEY,
  user_id       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  created_at    TEXT NOT NULL DEFAULT (datetime('now')),
  expires_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS follows (
  follower_id  INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  followee_id  INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  created_at   TEXT NOT NULL DEFAULT (datetime('now')),
  PRIMARY KEY (follower_id, followee_id),
  CHECK (follower_id <> followee_id)
);
CREATE INDEX IF NOT EXISTS follows_by_followee ON follows(followee_id);

-- A split-bill person can be an account (NULL = someone without one, e.g. a roommate who doesn't use the app).
ALTER TABLE people ADD COLUMN user_id INTEGER REFERENCES users(id);
CREATE UNIQUE INDEX IF NOT EXISTS people_one_per_user ON people(user_id) WHERE user_id IS NOT NULL;

-- Who a receipt / group belongs to. NULL rows (made before accounts) are given to the first account created.
ALTER TABLE receipts ADD COLUMN owner_id INTEGER REFERENCES users(id);
ALTER TABLE split_groups ADD COLUMN created_by INTEGER REFERENCES users(id);
