---
name: interspect-propose
description: "Frozen: interspect no longer proposes agent exclusions"
argument-hint: ""
disable-model-invocation: true
---

# Interspect Propose

**Frozen.** Detecting patterns and proposing agent exclusions from them is switched off, because the evidence behind it was too weak to choose reviewers with. Run nothing and write nothing. Tell the user this command is frozen and that stored data is kept.

What still works:

- `/interspect:interspect-override <agent>` excludes an agent by hand.
- `/interspect:interspect-revert <agent>` undoes an exclusion.
- `/interspect:interspect-correction` records a correction.
- `/interspect:interspect-status` shows what is stored.
