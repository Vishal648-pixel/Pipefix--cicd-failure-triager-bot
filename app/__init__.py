"""CI/CD failure triager + safe auto-fix PR bot (V1).

Rules-first, zero-key by default. A model is only an optional adapter for
ambiguous cases; the bot never auto-merges — a human always merges the PR.
"""

__version__ = "0.1.0"
