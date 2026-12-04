# Spec decisions

The problem statement contradicts itself in places. Section 17 says judges accept either reading if the team states which one. This file records every reading we chose. Each row names where it lives in the code, so a judge can check it.

**Errata reading: Part I numbers.** The synthetic fixtures use the Part I counts (for example, B has 4,080 canary requests and 181 errors on the stable route). When the organisers' `fixtures/` (or `fixtures/corrected/`) are dropped in, every number recomputes from them. Nothing in `app/core/` holds a scenario number.

| # | Conflict | Our reading | Where | Status |
|---|---|---|---|---|
| D1 | B: "0.7% is within the 99.9% objective" vs 0.7% being 7× burn | We say **not paging**, not "within objective". The single-window burn is 7×, but the 1h+5m pair is below 14.4×, so no tier fires. Both numbers are shown. | `app/core/slo/compute.py` | ✅ |
| D2 | Canary count: 4,080 vs 4,260 vs 4,242 | No count is hard-coded. Every number is computed from the rows, and tests build their own request sets. | `tests/test_observe.py` | ✅ |
| D3 | Canary lives on `ledger-service-canary` or `Rollout/payments-api` | The exclusion acts on the request flag `is_canary`, whatever object carries the canary. | `EXCLUSIONS` in `compute.py` | ✅ |
| D4 | Three amplification definitions (12÷4 = 3, retry/total, total÷(total−retry)) | All three are shown, each with its label. The budget is charged only on the user-visible rate. | `app/core/blast/` | ⏳ planned (step 3) |
| D5 | Commit at 02:01, but the fixture window is 02:00–02:05 at a flat 14.2% | Attribution never argues "errors started after the change". It ranks by mechanism (flag → signal → field), and time only filters out changes made after the window. | `app/core/attribution/attribute.py` | ✅ |
| D6 | Scaling 6→12 pods "changes nothing" vs errata #7 (the limit is per caller pod) | We make no scaling claim in any narrative or plan. Scaling is not on our ladder. | `app/config/safety.yaml` ladder | ✅ |
| D7 | G flaps 14%↔100% or 0.7%↔14% | We do not predict the flap size. The refusal rests on the controller's `self_heal` and `revert_seconds` from GitOps state. | `self_heal` guard in `app/core/safety/chain.py` | ✅ |
| D8 | a41f9c2: 4 min vs 22 min old, "hotfix", `is_emergency: false` | Every age is measured from the **Clock port**. With `CLOCK=fixture` (the default), "now" is the end of the observed window. In our A fixture a41f9c2 is a human change 20 min old, so the rollback is **HELD** until approved. The human-recency guard catches both readings (4 and 22 min). Emergency means the message matches `emergency_pattern` (only F's does). | `app/adapters/clock.py`; `recent human change`, `emergency pattern` guards | ✅ |
| D9 | R1: exclude canary and shed requests; errata #9: they are real user failures | Both. They are excluded from the SLI, and each rule shows the requests it removed and the error rate without it. | `ExclusionReport` | ✅ |
| D10 | VERIFYING → PLANNING on failure vs R6 "escalate, never loop" | `max_verify_attempts: 2` in `safety.yaml`. The first failed recovery returns to PLANNING; the second writes `incident_escalated` with the evidence bundle. | `app/api/main.py` `record_verification` | ✅ |
| D11 | A plan rejected in AWAITING_APPROVAL → NEEDS_REVIEW → ATTRIBUTING (re-attributes) | We follow the statement exactly, with no shortcuts. A rejection goes to NEEDS_REVIEW; the reviewer attributes again; then a new plan is made. The reason is in [ADR 0001](adr/0001-lifecycle-follows-the-statement.md). | `TRANSITIONS` in `app/core/lifecycle.py`; `POST /scenarios/{id}/rejections` | ✅ |
| D12 | E (one pod crashed) has no config object, but R2 needs object/field/value | The cause is the pod itself: object `Pod/<name>`, field `status.phase`, values e.g. `Running` → `CrashLoopBackOff`. Severity is SEV-2, with the blast radius limited to that replica, and the service is not named as the cause. | `app/core/blast/` | ⏳ planned (step 3) |
| D13 | "UNATTRIBUTED" is a severity, "NEEDS_REVIEW" is a status | They are two separate fields. Severity says how bad the impact is; status says where the workflow is. A declined attribution sets both. | `lifecycle.py` (status); severity ⏳ | partly |
| D14 | fx-rates-cache: "same pool" vs "not on the edge path" | We use exact name match after label normalisation. `fx-rates-cache` is never mapped to `fx-rates-service`, and an unknown name is reported as unknown. | `attribute.py` | ✅ |
| D15 | Appendix A.4 code claims exclusions but applies none (errata #11) | We do not use that code. Our SLI applies the configured exclusions. | `compute.py` | ✅ |
| D16 | Idempotency is checked before authorisation, so anyone can replay | We follow the statement's order. A replay must also match the same incident and action, else `409 IDEMPOTENCY_KEY_REUSED`. The replaying actor is recorded in `action_replayed`. The replayed outcome holds no secrets. | `submit` in `app/api/main.py` | ✅ |

## Values the statement leaves undefined (our placeholders, all editable in config)

| Value | Our choice | File |
|---|---|---|
| Failed recoveries before escalating | `max_verify_attempts: 2` | `app/config/safety.yaml` |
| Objects one action may change without approval | `max_auto_blast_radius: 1` | `app/config/safety.yaml` |
| Default autonomy | `autonomy_level: L2` (L0 = kill switch) | `app/config/safety.yaml` |
| Who may approve | `approvers: [platform-demo, em-demo]` | `app/config/safety.yaml` |
| Who counts as automation (not a human) | `automation_principals` regex | `app/config/safety.yaml` |
| Long windows with only 5 minutes of data | `assume_clean_history: true` (errata #5; the plan calls it `assumed_prior_window: clean`) | `app/config/slo.yaml` |
| What "now" is when measuring a change's age | `CLOCK=fixture`: the end of the observed window (`CLOCK=system` = wall clock) | environment, `app/adapters/clock.py` |
| "Recovered" | SLI after the change ≥ objective; "cause removed" (live value = rollback value) is recorded separately | `verify()` in `app/core/lifecycle.py` |
| What the indicator does after a rollback | `recovery` outcomes in each fixture, applied by the simulated cluster | `app/adapters/remediation/sim_cluster.py` |
