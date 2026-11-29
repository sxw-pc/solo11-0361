# Offline Edge Bundle

Materialize release cartridges and install verified file trees on disconnected edge sites. Each site has a platform, bounded slot capacity, a versioned physical inventory, and one atomically visible generation. The workbench models the installed content and alias in SQLite. Artifact bytes are synthetic UTF-8 text.

## Run offline

```sh
python -B -m edgebundle --db edge.sqlite demo
python -B -m edgebundle --db edge.sqlite snapshot site_heads
python -B -m edgebundle --db edge.sqlite audit
python -B -m unittest discover -s tests -t . -v
```

Use Python 3.11+ from the repository root. No dependency install is required. Use a fresh database for a separate demo; running the identical demo against an unchanged ledger returns the same original responses. To issue one command, use `python -B -m edgebundle --db edge.sqlite command ACTION REQUEST_ID JSON`. Use `-` instead of JSON to read standard input. Command refusals return 2. An audit mismatch returns 1.

## Command inputs

| Command | JSON fields |
| --- | --- |
| `declare-release` | `release`, `platform`, `manifest` |
| `record-cartridge` | `cartridge`, `target`, `format`, `entries`, `base` for delta only, optional `uses` |
| `materialize` | `image`, `cartridge`, `base_image` for delta only |
| `register-site` | `site`, `platform`, `quota` in bytes |
| `observe-site` | `site`, `generation`, `revision`, `previous` (prior revision or null), `observed` |
| `start-stage` | `stage`, `site`, `image` |
| `start-release-wave` | `release`, `candidates` (1–16 images), `pairs` (1–16 unique `{site, stage}`) |
| `copy-files` | `stage`, `files` |
| `verify-stage`, `activate`, `discard-stage` | `stage` |
| `authorize-recovery` | `grant`, `site`, `generation`, `operator`, `route`, `issuer` |
| `resolve-recovery` | `decision`, `site`, `generation`, `operator`, `grant` |

A manifest or observed inventory is a list of `{path, sha, bytes}` objects. SHA-256 covers the UTF-8 bytes of each individual file. Paths are relative portable lowercase file paths. A full cartridge or staged write contains `{path, content}` objects. Delta rows contain `{path, before, op}`. A `put` also requires `content`; `before` is null for a new path. `delete` requires the exact original digest. Every delta precondition describes the original base image, so changing a file into a directory is independent of edit order.

## Release and inventory decisions

Declare a platform-specific release manifest before recording media. Recording media preserves the declared payload even when a later materialization identifies a broken delta. A delta reads only a previously materialized image with the expected release ID and rechecks all its bytes against the base manifest. The exact target manifest must match before any target bytes are committed. A successfully materialized full and delta cartridge can share a release manifest and have distinct source provenance.

Inventory is independent of release intake. An observation extends the site's revision chain and is bound to the visible generation. An inventory containing unknown or changed files is valid evidence of drift. A delta needs an active release with a matching base ID and byte-for-byte observed metadata. Full replacement is possible with drift when the site has room. Capacity includes observed active bytes, retained fallback bytes, and the entire staged target. The fallback remains charged until visibility changes and the slot pointer is retired.

## Shared-media entitlement ledger

A cartridge may declare a non-negative integer `uses` when recorded. Omitting `uses` keeps the legacy unlimited behavior: no ledger row is created and every preinstall is marked `unlimited`. A cartridge with a cap gets one `entitlements` row whose pool is shared by every image materialized from that cartridge. The snapshot projection exposes `total`, `held`, and `consumed`; available rights are `total - held - consumed`.

Each `start-stage` holds one entitlement before its stage row is written, so an exhausted pool refuses with `entitlement_exhausted` and leaves no preinstall behind. Discarding an open stage returns its hold; activation converts the hold into a permanent `consumed` count that is never refunded, even when the site later changes releases. Any inventory observation (including a byte-identical `scan-site`) that advances the revision fences the open stage and releases its hold immediately, while the stage record itself stays visible with `entitlement_state = released`; activating that fenced stage is then refused. Replaying a request ID returns the archived outcome, so entitlements move at most once per request.

`start-release-wave` plans up to 16 site/stage pairs against 1–16 candidate images of one target release. Sites and stage identifiers must each be unique inside the batch. Each site is probed with the same platform, observed-inventory, delta-base, physical-slot, and capacity gates as the single-site entry; sites that fail every candidate are reported as not started and get no stage. The eligible sites and the shared cartridge pools are solved as a capacitated bipartite matching that maximizes the number of started sites, at most one stage per site. The reproducible tie break prefers delta media over full media (keeping full media available for sites without a qualifying base), then cartridge and image identifiers, then the submitted site order. The response lists every started site with its stage, image, and cartridge, plus the not-started sites.

## Staging and incident disposition

Each site can have one open stage. Copy operations may be partial and can model media faults with altered bytes. Verification hashes the bytes actually recorded in the copy and retains evidence of failed attempts. Copy again to correct missing or changed files. Successful verification freezes the stage. An intervening inventory observation fences off the stage even if it contains identical measurements. Discard it and begin against the new revision. Until activation commits, the site head continues to name the old release. Activation changes the head, history, and stage in one transaction and clears the inventory pointer. Observe the new generation before proposing another install.

A previously verified live slot becomes the fallback only if its current inventory still matches. An operator can close an incident by retaining observed-good current content under the continuity desk, or by restoring a verified fallback under the recovery desk. Grants bind one route to one site generation and operator. Recovery records name the actual visible image. The same generation can be resolved once.

`command_journal` contains original ordered requests and original outcomes, including failure outcomes. A repeated request ID with identical input returns the original result. A changed payload conflicts. Snapshot and audit use read-only SQLite connections. Audit reexecutes commands into an empty in-memory database and compares archived outcomes plus all materialized rows.
