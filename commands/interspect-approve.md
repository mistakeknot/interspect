---
name: interspect-approve
description: "Frozen: there are no new proposals to approve"
argument-hint: ""
disable-model-invocation: true
---

# Interspect Approve

**Frozen.** Approving proposed agent exclusions is switched off, because the evidence behind it was too weak to choose reviewers with. Run nothing and write nothing. Tell the user this command is frozen and that stored data is kept.

A proposal already waiting in `.claude/routing-overrides.json` excludes nobody. To act on one, exclude that agent by hand; to clear it, revert that agent.

What still works:

- `/interspect:interspect-override <agent>` excludes an agent by hand.
- `/interspect:interspect-revert <agent>` undoes an exclusion.
- `/interspect:interspect-correction` records a correction.
- `/interspect:interspect-status` shows what is stored.
