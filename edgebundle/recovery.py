"""Make a generation-bound incident disposition under a single-use local grant."""
from . import slots
from .codec import absent, accepted, choice, demand, fields, key, number, row
from .install import switch
from .inventory import compare_image, current, head

ISSUERS = {"retain": "continuity-desk", "restore": "recovery-desk"}


def authorize(db, request):
    r = fields(request, "grant", "site", "generation", "operator", "route", "issuer")
    grant, site, operator = (key(r[name]) for name in ("grant", "site", "operator"))
    generation = number(r["generation"], minimum=1)
    route = choice(r["route"], "retain", "restore")
    issuer = key(r["issuer"])
    demand(issuer == ISSUERS[route] and operator != issuer, "wrong_recovery_authority")
    state = head(db, site)
    demand(state["generation"] == generation, "grant_generation_stale", current=state["generation"])
    absent(db, "SELECT 1 FROM recovery_grants WHERE grant_id = ?", (grant,), "grant_exists")
    db.execute("INSERT INTO recovery_grants VALUES (?, ?, ?, ?, ?, ?)",
               (grant, site, generation, operator, route, issuer))
    return accepted("recovery_authorized", grant=grant, site=site, generation=generation, route=route)


def resolve(db, request):
    r = fields(request, "decision", "site", "generation", "operator", "grant")
    decision, site, operator, grant = (key(r[name]) for name in ("decision", "site", "operator", "grant"))
    generation = number(r["generation"], minimum=1)
    state = head(db, site)
    permission = row(db, "SELECT * FROM recovery_grants WHERE grant_id = ?", (grant,), "unknown_grant")
    demand((site, generation, operator) == (permission["site"], permission["generation"], permission["operator"]),
           "recovery_scope_mismatch")
    demand(state["generation"] == generation, "recovery_generation_stale", current=state["generation"])
    absent(db, "SELECT 1 FROM recoveries WHERE site = ? AND prior_generation = ?", (site, generation),
           "generation_already_resolved")
    absent(db, "SELECT 1 FROM recoveries WHERE decision = ?", (decision,), "decision_exists")
    absent(db, "SELECT 1 FROM stages WHERE site = ? AND state IN ('writing','failed','verified')",
           (site,), "site_has_open_stage")
    observed = current(db, state)
    if permission["route"] == "retain":
        active = state["active"]
        drift = compare_image(db, observed, active)
        demand(not any(drift.values()), "retain_requires_verified_inventory", **drift)
        demand(slots.matches(db, site, "active", active), "live_slot_bytes_inconsistent")
        result_generation = generation
    else:
        active = state["fallback"]
        demand(active is not None, "no_verified_fallback")
        slots.restore(db, site, active)
        result_generation = switch(db, state, active, None, decision)
    db.execute("INSERT INTO recoveries VALUES (?, ?, ?, ?, ?, ?, ?)",
               (decision, grant, site, generation, result_generation, active, permission["route"]))
    return accepted("release_retained" if permission["route"] == "retain" else "fallback_restored",
                    site=site, visible=active, generation=result_generation, decision=decision)


HANDLERS = {"authorize-recovery": authorize, "resolve-recovery": resolve}
