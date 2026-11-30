CREATE TABLE IF NOT EXISTS releases (
    release TEXT PRIMARY KEY,
    platform TEXT NOT NULL,
    manifest TEXT NOT NULL,
    tree_hash TEXT NOT NULL,
    bytes INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS cartridges (
    cartridge TEXT PRIMARY KEY,
    target TEXT NOT NULL REFERENCES releases(release),
    base TEXT REFERENCES releases(release),
    format TEXT NOT NULL CHECK(format IN ('full', 'delta')),
    entries TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS materializations (
    image TEXT PRIMARY KEY,
    cartridge TEXT NOT NULL REFERENCES cartridges(cartridge),
    release TEXT NOT NULL REFERENCES releases(release),
    base_image TEXT REFERENCES materializations(image),
    tree_hash TEXT NOT NULL,
    bytes INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS image_files (
    image TEXT NOT NULL REFERENCES materializations(image),
    path TEXT NOT NULL,
    content TEXT NOT NULL,
    sha TEXT NOT NULL,
    bytes INTEGER NOT NULL,
    PRIMARY KEY(image, path)
);
CREATE TABLE IF NOT EXISTS sites (
    site TEXT PRIMARY KEY,
    platform TEXT NOT NULL,
    quota INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS inventories (
    site TEXT NOT NULL REFERENCES sites(site),
    revision INTEGER NOT NULL,
    generation INTEGER NOT NULL,
    previous INTEGER,
    observed TEXT NOT NULL,
    tree_hash TEXT NOT NULL,
    bytes INTEGER NOT NULL,
    PRIMARY KEY(site, revision),
    FOREIGN KEY(site, previous) REFERENCES inventories(site, revision)
);
CREATE TABLE IF NOT EXISTS site_heads (
    site TEXT PRIMARY KEY REFERENCES sites(site),
    generation INTEGER NOT NULL,
    active TEXT REFERENCES materializations(image),
    fallback TEXT REFERENCES materializations(image),
    inventory_revision INTEGER,
    FOREIGN KEY(site, inventory_revision) REFERENCES inventories(site, revision)
);
CREATE TABLE IF NOT EXISTS stages (
    stage TEXT PRIMARY KEY,
    site TEXT NOT NULL REFERENCES sites(site),
    image TEXT NOT NULL REFERENCES materializations(image),
    inventory_revision INTEGER NOT NULL,
    generation INTEGER NOT NULL,
    required_bytes INTEGER NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('writing', 'failed', 'verified', 'activated', 'discarded')),
    FOREIGN KEY(site, inventory_revision) REFERENCES inventories(site, revision)
);
CREATE UNIQUE INDEX IF NOT EXISTS one_open_stage ON stages(site)
    WHERE state IN ('writing', 'failed', 'verified');
CREATE TABLE IF NOT EXISTS stage_files (
    stage TEXT NOT NULL REFERENCES stages(stage),
    path TEXT NOT NULL,
    content TEXT NOT NULL,
    sha TEXT NOT NULL,
    bytes INTEGER NOT NULL,
    PRIMARY KEY(stage, path)
);
CREATE TABLE IF NOT EXISTS readbacks (
    stage TEXT NOT NULL REFERENCES stages(stage),
    attempt INTEGER NOT NULL,
    observed TEXT NOT NULL,
    differences TEXT NOT NULL,
    passed INTEGER NOT NULL,
    PRIMARY KEY(stage, attempt)
);
CREATE TABLE IF NOT EXISTS activations (
    site TEXT NOT NULL REFERENCES sites(site),
    generation INTEGER NOT NULL,
    active TEXT NOT NULL REFERENCES materializations(image),
    previous TEXT REFERENCES materializations(image),
    cause TEXT NOT NULL,
    PRIMARY KEY(site, generation)
);
CREATE TABLE IF NOT EXISTS recovery_grants (
    grant_id TEXT PRIMARY KEY,
    site TEXT NOT NULL REFERENCES sites(site),
    generation INTEGER NOT NULL,
    operator TEXT NOT NULL,
    route TEXT NOT NULL CHECK(route IN ('retain', 'restore')),
    issuer TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS recoveries (
    decision TEXT PRIMARY KEY,
    grant_id TEXT NOT NULL UNIQUE REFERENCES recovery_grants(grant_id),
    site TEXT NOT NULL REFERENCES sites(site),
    prior_generation INTEGER NOT NULL,
    result_generation INTEGER NOT NULL,
    visible TEXT NOT NULL REFERENCES materializations(image),
    route TEXT NOT NULL,
    UNIQUE(site, prior_generation)
);
CREATE TABLE IF NOT EXISTS live_slots (
    site TEXT NOT NULL REFERENCES sites(site),
    role TEXT NOT NULL CHECK(role IN ('active', 'fallback')),
    image TEXT NOT NULL REFERENCES materializations(image),
    observed_revision INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(site, role)
);
CREATE TABLE IF NOT EXISTS slot_files (
    site TEXT NOT NULL,
    role TEXT NOT NULL,
    path TEXT NOT NULL,
    content TEXT NOT NULL,
    PRIMARY KEY(site, role, path),
    FOREIGN KEY(site, role) REFERENCES live_slots(site, role) ON DELETE CASCADE
);
-- Trial boot partition: app requirements, fixed standby slot, and single-round dispositions.
CREATE TABLE IF NOT EXISTS image_apps (
    image TEXT PRIMARY KEY REFERENCES materializations(image),
    service TEXT NOT NULL,
    requires TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS site_capabilities (
    site TEXT PRIMARY KEY REFERENCES sites(site),
    apps TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS standby_slots (
    site TEXT PRIMARY KEY REFERENCES sites(site),
    stage TEXT NOT NULL REFERENCES stages(stage),
    image TEXT NOT NULL REFERENCES materializations(image),
    tree_hash TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS standby_files (
    site TEXT NOT NULL REFERENCES standby_slots(site),
    path TEXT NOT NULL,
    content TEXT NOT NULL,
    PRIMARY KEY(site, path)
);
CREATE TABLE IF NOT EXISTS trial_rounds (
    round_id TEXT PRIMARY KEY,
    site TEXT NOT NULL REFERENCES sites(site),
    standby_image TEXT NOT NULL REFERENCES materializations(image),
    standby_hash TEXT NOT NULL,
    readback_attempt INTEGER NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('open', 'switched', 'closed')),
    evidence_digest TEXT,
    UNIQUE(site)
);
CREATE TABLE IF NOT EXISTS trial_attempts (
    round_id TEXT NOT NULL REFERENCES trial_rounds(round_id),
    attempt INTEGER NOT NULL,
    passed INTEGER NOT NULL,
    service TEXT,
    missing_apps TEXT NOT NULL,
    evidence_digest TEXT,
    PRIMARY KEY(round_id, attempt)
);
CREATE TABLE IF NOT EXISTS site_inbox (
    message_id TEXT PRIMARY KEY,
    msg_type TEXT NOT NULL,
    round_id TEXT NOT NULL,
    payload TEXT NOT NULL,
    digest TEXT NOT NULL,
    received_seq INTEGER NOT NULL UNIQUE,
    request_id TEXT NOT NULL,
    outcome TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS trial_dispositions (
    site TEXT NOT NULL,
    round_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('switch', 'retain')),
    request_id TEXT NOT NULL,
    generation INTEGER NOT NULL,
    active_image TEXT NOT NULL,
    evidence_digest TEXT,
    receipt_digest TEXT NOT NULL,
    PRIMARY KEY(site, round_id)
);
CREATE TABLE IF NOT EXISTS trial_closures (
    round_id TEXT PRIMARY KEY REFERENCES trial_rounds(round_id),
    site TEXT NOT NULL REFERENCES sites(site),
    reason TEXT NOT NULL,
    evidence_digest TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS site_outbox (
    round_id TEXT NOT NULL,
    msg_type TEXT NOT NULL,
    message_id TEXT NOT NULL,
    payload TEXT NOT NULL,
    digest TEXT NOT NULL,
    request_id TEXT NOT NULL,
    PRIMARY KEY(round_id, msg_type)
);
-- Control-side ledger: single-use retain grant, durable outbox, and round disposition.
CREATE TABLE IF NOT EXISTS control_grants (
    grant_id TEXT PRIMARY KEY,
    site TEXT NOT NULL,
    generation INTEGER NOT NULL,
    operator TEXT NOT NULL,
    issuer TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('held', 'restricted', 'used'))
);
CREATE TABLE IF NOT EXISTS control_reports (
    site TEXT NOT NULL,
    round_id TEXT NOT NULL,
    report_digest TEXT NOT NULL,
    payload TEXT NOT NULL,
    request_id TEXT NOT NULL,
    PRIMARY KEY(site, round_id)
);
CREATE TABLE IF NOT EXISTS control_outbox (
    message_id TEXT PRIMARY KEY,
    msg_type TEXT NOT NULL,
    site TEXT NOT NULL,
    round_id TEXT,
    request_id TEXT NOT NULL,
    payload TEXT NOT NULL,
    digest TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('prepared', 'released', 'delivered'))
);
CREATE TABLE IF NOT EXISTS control_restrictions (
    site TEXT NOT NULL,
    round_id TEXT NOT NULL,
    grant_id TEXT NOT NULL REFERENCES control_grants(grant_id),
    message_id TEXT,
    state TEXT NOT NULL CHECK(state IN ('active', 'finalized')),
    PRIMARY KEY(site, round_id)
);
CREATE TABLE IF NOT EXISTS control_dispositions (
    site TEXT NOT NULL,
    round_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('switch', 'retain')),
    grant_id TEXT,
    request_id TEXT NOT NULL,
    receipt_digest TEXT NOT NULL,
    PRIMARY KEY(site, round_id)
);
CREATE TABLE IF NOT EXISTS control_inbox (
    message_id TEXT PRIMARY KEY,
    msg_type TEXT NOT NULL,
    round_id TEXT NOT NULL,
    payload TEXT NOT NULL,
    digest TEXT NOT NULL,
    received_seq INTEGER NOT NULL UNIQUE,
    request_id TEXT NOT NULL,
    outcome TEXT NOT NULL
);
