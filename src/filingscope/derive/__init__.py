"""Layer 3 — differences between two Layer 2 snapshots.

Nothing in this package observes a transaction. Form 13F carries no trade
dates, so every number here is the difference between two quarter-end
snapshots: a position may have moved on any day between them, and one opened
and closed inside a single quarter never appears at all. The vocabulary is
"increased" and "decreased", never "bought" and "sold".
"""

from __future__ import annotations

from filingscope.derive import deltas

__all__ = ["deltas"]
