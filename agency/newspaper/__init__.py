"""
Pattern Project - Newspaper package

The editorial layer of Newspaper Mode (see docs/reference/NEWSPAPER.md).
Everything below this package — feeds, the cost ledger, the structured
runner, the briefing seam — is a general primitive; everything in here may
know the word "edition".

Modules:
    policy.py    — the authored conscience: policy.toml + per-person
                   standing-interest files, versioned, fail-soft
    pipeline.py  — pure-code stages: dedup, suppressions, delta, convergence,
                   embargo, scoring (no LLM anywhere)
    wire_room.py — Haiku enrichment of surviving candidates via the
                   structured delegate runner (summary, entities, claims)
    slate.py     — orchestrates a pipeline run into a scored candidate slate
                   (selection into an actual edition is the assembler's job)
    assembler.py — channel selection within the policy budget, then the
                   day's edition row
    edition.py   — the editions table: one row per day, built → delivered
    delivery.py  — briefing provider (the compose prompt) + the daily
                   edition worker
"""
