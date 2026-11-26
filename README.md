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

A manifest or observed inventory is a list of `{path, sha, bytes}` objects. SHA-256 covers the UTF-8 bytes of each individual file. Paths are relative portable lowercase file paths. A full cartridge or staged write contains `{path, content}` objects. Delta rows contain `{path, before, op}`. A `put` also requires `content`; `before` is null for a new path. `delete` requires the exact original digest. Every delta precondition describes the original base image, so changing a file into a directory is independent of edit order.

## Release and inventory decisions

Declare a platform-specific release manifest before recording media. Recording media preserves the declared payload even when a later materialization identifies a broken delta. A delta reads only a previously materialized image with the expected release ID and rechecks all its bytes against the base manifest. The exact target manifest must match before any target bytes are committed. A successfully materialized full and delta cartridge can share a release manifest and have distinct source provenance.

Inventory is independent of release intake. An observation extends the site's revision chain and is bound to the visible generation. An inventory containing unknown or changed files is valid evidence of drift. A delta needs an active release with a matching base ID and byte-for-byte observed metadata. Full replacement is possible with drift when the site has room. Capacity includes observed active bytes, retained fallback bytes, and the entire staged target. The fallback remains charged until visibility changes and the slot pointer is retired.

## Staging and incident disposition

Each site can have one open stage. Copy operations may be partial and can model media faults with altered bytes. Verification hashes the bytes actually recorded in the copy and retains evidence of failed attempts. Copy again to correct missing or changed files. Successful verification freezes the stage. An intervening inventory observation fences off the stage even if it contains identical measurements. Discard it and begin against the new revision. Until activation commits, the site head continues to name the old release. Activation changes the head, history, and stage in one transaction and clears the inventory pointer. Observe the new generation before proposing another install.

A previously verified live slot becomes the fallback only if its current inventory still matches. An operator can close an incident by retaining observed-good current content under the continuity desk, or by restoring a verified fallback under the recovery desk. Grants bind one route to one site generation and operator. Recovery records name the actual visible image. The same generation can be resolved once.

`command_journal` contains original ordered requests and original outcomes, including failure outcomes. A repeated request ID with identical input returns the original result. A changed payload conflicts. Snapshot and audit use read-only SQLite connections. Audit reexecutes commands into an empty in-memory database and compares archived outcomes plus all materialized rows.
