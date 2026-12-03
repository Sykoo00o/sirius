"""Sirius CRM: a read model over the funnel apps' own SQLite files.

One contact per (brand, email), with a lifecycle stage computed from facts the funnels already
record. Standalone like `marketing_agent`: stdlib only, no import of `backend/engine`, and it
never writes to a funnel's database. Build order and design: the CRM entry in
`SIRIUS_MASTER_BLUEPRINT.md`'s execution log.
"""
