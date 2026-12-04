# ADR 0001: The incident lifecycle follows the statement exactly

**Status:** accepted · 4 Dec 2026

## Context

Section 10 (Figure 5) of the problem statement defines the incident states and every allowed move between them. One rule looks odd: if an approver rejects a plan in AWAITING_APPROVAL, the incident goes to NEEDS_REVIEW. From there it can only move to ATTRIBUTING, so rejecting a plan restarts attribution (audit item D11).

Our first version added shortcuts, such as NEEDS_REVIEW → PLANNING and DETECTED → PLANNING, to save a step.

## Decision

`TRANSITIONS` in `app/core/lifecycle.py` is exactly Figure 5, with no shortcuts. Our implementation plan says so ("Spec মেনে চলব; ADR-এ কারণ লিখব").

- A plan can only be recorded from ATTRIBUTED, so attribution comes first. A declined cause (NEEDS_REVIEW, e.g. scenario P) cannot be planned.
- `POST /scenarios/{id}/rejections` (approvers only) moves AWAITING_APPROVAL → NEEDS_REVIEW. A reviewer then records the attribution again, moving NEEDS_REVIEW → ATTRIBUTING → ATTRIBUTED, and plans again.
- Staying in the same state (recording a plan twice, verifying twice) is not a transition and is allowed.
- Any other move is `409 INVALID_TRANSITION`. The message names the current state, and nothing is written.

## Why the odd rule is acceptable

A rejected plan often means the cause itself is in doubt. For example, in F the "bad" change was a deliberate emergency mitigation. Sending the incident back through attribution makes a human confirm the cause before a new plan is made. Attribution is fast and deterministic, so the extra step costs seconds.

## Consequences

- Judges see the exact lifecycle they were given. Every invalid move has a test (`tests/test_lifecycle.py`).
- The console must record the attribution before the plan. It shows the 409's hint when the order is wrong.
