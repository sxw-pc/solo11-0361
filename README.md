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
| `record-cartridge` | `cartridge`, `target`, `format`, `entries`, `base` for delta only |
| `materialize` | `image`, `cartridge`, `base_image` for delta only |
| `register-site` | `site`, `platform`, `quota` in bytes |
| `observe-site` | `site`, `generation`, `revision`, `previous` (prior revision or null), `observed` |
| `start-stage` | `stage`, `site`, `image` |
| `copy-files` | `stage`, `files` |
| `verify-stage`, `activate`, `discard-stage` | `stage` |
| `authorize-recovery` | `grant`, `site`, `generation`, `operator`, `route`, `issuer` |
| `resolve-recovery` | `decision`, `site`, `generation`, `operator`, `grant` |
| `set-image-app` | `image`, `service`, `requires` (app capability identifiers) |
| `equip-site` | `site`, `apps` (capability identifiers physically present) |
| `preload-standby` | `site`, `stage` (verified stage copied into the fixed standby slot) |
| `open-trial`, `trial-boot` | `round`, plus `site` for open |
| `site-send-report`, `close-trial` | `round`, plus `reason` for close |
| `site-serve`, `site-receive`, `site-outbox-message` | `site` / `message` / `round`+`msg_type` |
| `control-record-grant` | `grant`, `site`, `generation`, `operator`, `issuer` |
| `control-receive-report`, `control-receive` | `message` |
| `control-prepare-permit` | `round`, `site` (non-executable preparation notice) |
| `control-release-permit` | `round`, `site`, `grant` (executable go-live permit) |
| `control-retain-now`, `control-settle-retain` | `round`, `site`, `grant`, plus `decision` for retain-now |
| `control-outbox-message` | `request_id` |

A manifest or observed inventory is a list of `{path, sha, bytes}` objects. SHA-256 covers the UTF-8 bytes of each individual file. Paths are relative portable lowercase file paths. A full cartridge or staged write contains `{path, content}` objects. Delta rows contain `{path, before, op}`. A `put` also requires `content`; `before` is null for a new path. `delete` requires the exact original digest. Every delta precondition describes the original base image, so changing a file into a directory is independent of edit order.

## Trial boot partition

The site and the control machine keep separate SQLite ledgers and exchange only self-describing, digest-sealed messages through an independent carrier directory (`carrier dispatch|pending|read|deliver|verify`). Neither ledger reads the other's files. A message that has left the sending process remains readable from the carrier and can be delivered later unchanged, so neither a successful send nor an application answer is treated as a cutover receipt.

A verified stage may be preloaded into the fixed standby slot with `preload-standby`. A trial round binds one standby image, its byte tree hash, and the exact passing readback attempt. `trial-boot` starts the standby bytes as a separate process and persists the answer; an image whose required apps (for example `accelerator`) are absent fails even when its readback passed. A go-live permit is accepted only when it matches the site, the original service generation, the preloaded bytes, the readback round, and a persisted passing boot. Failing any condition keeps the site serving A; a normal `activate` on a preloaded stage is refused with `trial_activate_blocked`, while installs that never enter the partition keep their existing behavior.

Releasing an executable permit transfers this round's cutover right to the site and simultaneously records an independent retain restriction: the single-use retain grant moves to `restricted` and cannot be written off while the permit is in flight or after it is delivered, until a site receipt returns. A preparation notice (`control-prepare-permit`) is not executable and leaves the grant held, so the control machine can instead complete the retain itself with `control-retain-now`. A site can surrender an unexercised round with `close-trial`; a late permit is then durably rejected without a cutover, and after the handback is booked the same grant settles exactly one retain with `control-settle-retain`. A switched round can never be closed or retained afterward. Re-delivering an identical message or replaying a request id returns the stored outcome and never creates a second disposition; each side's durable receipts point at the same single switch or retain.

## Release and inventory decisions

Declare a platform-specific release manifest before recording media. Recording media preserves the declared payload even when a later materialization identifies a broken delta. A delta reads only a previously materialized image with the expected release ID and rechecks all its bytes against the base manifest. The exact target manifest must match before any target bytes are committed. A successfully materialized full and delta cartridge can share a release manifest and have distinct source provenance.

Inventory is independent of release intake. An observation extends the site's revision chain and is bound to the visible generation. An inventory containing unknown or changed files is valid evidence of drift. A delta needs an active release with a matching base ID and byte-for-byte observed metadata. Full replacement is possible with drift when the site has room. Capacity includes observed active bytes, retained fallback bytes, and the entire staged target. The fallback remains charged until visibility changes and the slot pointer is retired.

## Staging and incident disposition

Each site can have one open stage. Copy operations may be partial and can model media faults with altered bytes. Verification hashes the bytes actually recorded in the copy and retains evidence of failed attempts. Copy again to correct missing or changed files. Successful verification freezes the stage. An intervening inventory observation fences off the stage even if it contains identical measurements. Discard it and begin against the new revision. Until activation commits, the site head continues to name the old release. Activation changes the head, history, and stage in one transaction and clears the inventory pointer. Observe the new generation before proposing another install.

A previously verified live slot becomes the fallback only if its current inventory still matches. An operator can close an incident by retaining observed-good current content under the continuity desk, or by restoring a verified fallback under the recovery desk. Grants bind one route to one site generation and operator. Recovery records name the actual visible image. The same generation can be resolved once.

`command_journal` contains original ordered requests and original outcomes, including failure outcomes. A repeated request ID with identical input returns the original result. A changed payload conflicts. Snapshot and audit use read-only SQLite connections. Audit reexecutes commands into an empty in-memory database and compares archived outcomes plus all materialized rows.
