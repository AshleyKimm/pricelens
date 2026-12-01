-- Layer 5: expense splitter. Names of people stay in this local database and never go to a model.
CREATE TABLE IF NOT EXISTS people (
  id        INTEGER PRIMARY KEY,
  name      TEXT NOT NULL,
  name_key  TEXT NOT NULL UNIQUE           -- lower-cased, single-spaced: "Sam" and "sam " are one person
);

CREATE TABLE IF NOT EXISTS split_groups (
  id          INTEGER PRIMARY KEY,
  name        TEXT NOT NULL,
  currency    TEXT NOT NULL CHECK (currency IN ('USD', 'CAD')),   -- one currency per group, never mixed
  created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS group_members (
  group_id   INTEGER NOT NULL REFERENCES split_groups(id) ON DELETE CASCADE,
  person_id  INTEGER NOT NULL REFERENCES people(id),
  PRIMARY KEY (group_id, person_id)
);

CREATE TABLE IF NOT EXISTS group_receipts (
  group_id    INTEGER NOT NULL REFERENCES split_groups(id) ON DELETE CASCADE,
  receipt_id  INTEGER NOT NULL REFERENCES receipts(id) ON DELETE CASCADE,
  payer_id    INTEGER NOT NULL,
  PRIMARY KEY (group_id, receipt_id),
  FOREIGN KEY (group_id, payer_id) REFERENCES group_members(group_id, person_id)
);

-- One split per line per group, so the same receipt can be split differently in two groups.
-- Keyed by line_items.id: correcting a receipt replaces its lines, which deletes their splits (CASCADE),
-- so a stale split can never be applied to changed lines. The receipt then shows as not fully assigned.
CREATE TABLE IF NOT EXISTS line_splits (
  group_id      INTEGER NOT NULL REFERENCES split_groups(id) ON DELETE CASCADE,
  line_item_id  INTEGER NOT NULL REFERENCES line_items(id) ON DELETE CASCADE,
  mode          TEXT NOT NULL CHECK (mode IN ('shares', 'percent', 'amount')),
  PRIMARY KEY (group_id, line_item_id)
);

CREATE TABLE IF NOT EXISTS line_split_parts (
  group_id      INTEGER NOT NULL,
  line_item_id  INTEGER NOT NULL,
  person_id     INTEGER NOT NULL,
  value         INTEGER NOT NULL,          -- shares | basis points (100% = 10000) | cents
  PRIMARY KEY (group_id, line_item_id, person_id),
  FOREIGN KEY (group_id, line_item_id) REFERENCES line_splits(group_id, line_item_id) ON DELETE CASCADE,
  FOREIGN KEY (group_id, person_id) REFERENCES group_members(group_id, person_id)
);
