-- Shared GRI schema (all data synthetic). The generator writes the first seven tables;
-- ingestion writes chunks and chunks_fts; everything else reads with a read-only connection.

CREATE TABLE IF NOT EXISTS partners (
  partner_id TEXT PRIMARY KEY,
  name       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS resorts (
  resort_id      TEXT PRIMARY KEY,
  name           TEXT NOT NULL,
  brand          TEXT NOT NULL,
  partner_id     TEXT REFERENCES partners(partner_id),
  region         TEXT NOT NULL,
  country        TEXT NOT NULL,
  city           TEXT NOT NULL,
  amenities      TEXT NOT NULL,              -- comma-separated
  accepts_tokens INTEGER NOT NULL CHECK (accepts_tokens IN (0, 1))
);

CREATE TABLE IF NOT EXISTS members (
  member_id      TEXT PRIMARY KEY,
  name           TEXT NOT NULL,              -- never sent to the LLM
  email          TEXT NOT NULL,              -- never sent to the LLM
  home_region    TEXT NOT NULL,
  tier           TEXT NOT NULL CHECK (tier IN ('Member', 'Silver', 'Gold')),
  joined_at      TEXT NOT NULL,
  dues_current   INTEGER NOT NULL CHECK (dues_current IN (0, 1)),
  home_resort_id TEXT REFERENCES resorts(resort_id)
);

CREATE TABLE IF NOT EXISTS availability (
  resort_id       TEXT NOT NULL REFERENCES resorts(resort_id),
  stay_date       TEXT NOT NULL,
  available_units INTEGER NOT NULL CHECK (available_units >= 0),
  rt_per_night    INTEGER NOT NULL CHECK (rt_per_night >= 0),
  PRIMARY KEY (resort_id, stay_date)
);

CREATE TABLE IF NOT EXISTS bookings (
  booking_id TEXT PRIMARY KEY,
  member_id  TEXT NOT NULL REFERENCES members(member_id),
  resort_id  TEXT NOT NULL REFERENCES resorts(resort_id),
  check_in   TEXT NOT NULL,
  nights     INTEGER NOT NULL CHECK (nights > 0),
  status     TEXT NOT NULL CHECK (status IN ('booked', 'completed', 'cancelled')),
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS token_tx (
  tx_id           TEXT PRIMARY KEY,
  member_id       TEXT NOT NULL REFERENCES members(member_id),
  ts              TEXT NOT NULL,
  type            TEXT NOT NULL CHECK (type IN ('purchase', 'earn', 'redeem', 'transfer_out',
                                                'transfer_in', 'refund', 'expire', 'fee')),
  amount          INTEGER NOT NULL CHECK (amount <> 0),  -- signed RT: credits +, debits -
  ref_tx_id       TEXT,                                  -- transfer pair or reversed transaction
  counterparty_id TEXT,
  resort_id       TEXT,
  partner_id      TEXT,
  booking_id      TEXT,
  device_id       TEXT NOT NULL,
  channel         TEXT NOT NULL CHECK (channel IN ('web', 'app', 'call_center', 'partner'))
);

-- Ground truth for planted fraud: read only by the evaluation, never by the detector.
CREATE TABLE IF NOT EXISTS fraud_truth (
  tx_id          TEXT NOT NULL REFERENCES token_tx(tx_id),
  pattern        TEXT NOT NULL,
  case_member_id TEXT NOT NULL,
  case_date      TEXT NOT NULL,
  is_holdout     INTEGER NOT NULL DEFAULT 0 CHECK (is_holdout IN (0, 1))  -- variant the rules were not tuned on
);

CREATE TABLE IF NOT EXISTS chunks (
  chunk_id       TEXT PRIMARY KEY,
  doc_id         TEXT NOT NULL,
  title          TEXT NOT NULL,
  version        TEXT NOT NULL,
  section        TEXT NOT NULL,
  effective_from TEXT NOT NULL,
  effective_to   TEXT,
  authority      TEXT NOT NULL CHECK (authority IN ('policy', 'guide', 'faq')),
  programme      TEXT NOT NULL,
  region         TEXT NOT NULL,
  text           TEXT NOT NULL
);

-- Porter stemming lets "refunds" match "refund" and "cancelled" match "cancel".
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(chunk_id UNINDEXED, title, section, text, tokenize = 'porter unicode61');

-- Indexes on the columns we filter and join on.
CREATE INDEX IF NOT EXISTS idx_tx_member_ts ON token_tx(member_id, ts);
CREATE INDEX IF NOT EXISTS idx_tx_type_ts ON token_tx(type, ts);
CREATE INDEX IF NOT EXISTS idx_bookings_member_checkin ON bookings(member_id, check_in);
CREATE INDEX IF NOT EXISTS idx_availability_date ON availability(stay_date);
CREATE INDEX IF NOT EXISTS idx_resorts_region ON resorts(region);
CREATE INDEX IF NOT EXISTS idx_fraud_truth_case ON fraud_truth(case_member_id, case_date);
