-- Layer 7: food posts (with optional linked groceries), reactions, comments, recipes.
CREATE TABLE IF NOT EXISTS recipes (
  id          INTEGER PRIMARY KEY,
  user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  title       TEXT NOT NULL,
  servings    INTEGER CHECK (servings IS NULL OR servings BETWEEN 1 AND 100),
  minutes     INTEGER CHECK (minutes IS NULL OR minutes BETWEEN 1 AND 10000),
  steps       TEXT NOT NULL DEFAULT '',
  photo_sha256 TEXT,
  created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS recipe_ingredients (
  recipe_id  INTEGER NOT NULL REFERENCES recipes(id) ON DELETE CASCADE,
  position   INTEGER NOT NULL,
  amount     TEXT NOT NULL DEFAULT '',          -- "2", "1 cup", "a pinch": free text, shown as written
  item       TEXT NOT NULL,                     -- "eggs": also what prices are looked up by
  PRIMARY KEY (recipe_id, position)
);

CREATE TABLE IF NOT EXISTS posts (
  id           INTEGER PRIMARY KEY,
  user_id      INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  body         TEXT NOT NULL DEFAULT '',
  photo_sha256 TEXT,
  recipe_id    INTEGER REFERENCES recipes(id) ON DELETE SET NULL,
  created_at   TEXT NOT NULL DEFAULT (datetime('now')),
  CHECK (body <> '' OR photo_sha256 IS NOT NULL)          -- a post has a photo, words, or both
);
CREATE INDEX IF NOT EXISTS posts_by_user ON posts(user_id, created_at);

-- Groceries the poster chose to show on a post: individual lines from their own receipts, never a whole receipt.
CREATE TABLE IF NOT EXISTS post_items (
  post_id       INTEGER NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
  line_item_id  INTEGER NOT NULL REFERENCES line_items(id) ON DELETE CASCADE,
  PRIMARY KEY (post_id, line_item_id)
);

CREATE TABLE IF NOT EXISTS reactions (
  post_id     INTEGER NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
  user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  kind        TEXT NOT NULL CHECK (kind IN ('love', 'yum', 'fire', 'clap')),
  created_at  TEXT NOT NULL DEFAULT (datetime('now')),
  PRIMARY KEY (post_id, user_id, kind)
);

CREATE TABLE IF NOT EXISTS comments (
  id          INTEGER PRIMARY KEY,
  post_id     INTEGER NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
  user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  body        TEXT NOT NULL CHECK (length(body) BETWEEN 1 AND 280),
  created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS comments_by_post ON comments(post_id, id);
