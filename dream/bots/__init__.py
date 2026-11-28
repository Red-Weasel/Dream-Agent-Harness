"""Bots: named teammates, each with its own instructions, memory, files and engine (DREAM-299 to DREAM-305).

Phase 0 (DREAM-299) shipped the page in ``static/``, drawn from sample data. Phase 1 (DREAM-300) adds the real backend
behind it: the bot store (``paths``, ``store``: folders, versions, settings, the Keep / Revert check and the launch
environment), the runner, and the ``--bot`` session mode; see docs/specs/2026-10-15-bots-tab-plan.md.
"""
