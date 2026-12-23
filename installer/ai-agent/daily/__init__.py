"""Daily parameter/object snapshot, previous-day comparison and change notification.

Deterministic by design: no model call participates in the comparison. Daily activation is
per server and independent of the collection grade, and nothing in this package imports the
Tier 1 trigger.
"""
