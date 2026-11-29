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
    entries TEXT NOT NULL,
    uses INTEGER CHECK(uses IS NULL OR uses >= 0)
);
CREATE TABLE IF NOT EXISTS entitlements (
    cartridge TEXT PRIMARY KEY REFERENCES cartridges(cartridge),
    total INTEGER NOT NULL CHECK(total >= 0),
    held INTEGER NOT NULL DEFAULT 0 CHECK(held >= 0),
    consumed INTEGER NOT NULL DEFAULT 0 CHECK(consumed >= 0),
    CHECK(held + consumed <= total)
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
    entitlement_state TEXT NOT NULL DEFAULT 'unlimited'
        CHECK(entitlement_state IN ('held', 'unlimited', 'released', 'consumed')),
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
