-- Invite-only sign-up after the first account. The link carries a random token; only its SHA-256 is stored (like
-- sessions), so a copy of the database can't be used to sign up. Single use, expires after 7 days.
CREATE TABLE IF NOT EXISTS invites (
  id            INTEGER PRIMARY KEY,
  token_sha256  TEXT NOT NULL UNIQUE,
  created_by    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  created_at    TEXT NOT NULL DEFAULT (datetime('now')),
  expires_at    TEXT NOT NULL,
  used_by       INTEGER REFERENCES users(id) ON DELETE SET NULL,
  used_at       TEXT
);
CREATE INDEX IF NOT EXISTS invites_by_creator ON invites(created_by);
