---
name: interspect-tune
description: "Frozen: interspect no longer writes tuning overlays"
argument-hint: ""
disable-model-invocation: true
---

# Interspect Tune

**Frozen.** Generating tuning overlays for agents, tools and skills is switched off, because the evidence behind it was too weak to choose reviewers with. Run nothing and write nothing. Tell the user this command is frozen and that stored data is kept.

Overlay files already in `.clavain/interspect/overlays/` are kept, but interspect no longer adds them to sessions. A review tool that reads that folder itself may still use them; to stop that, set `active: false` in the file.

What still works:

- `/interspect:interspect-override <agent>` excludes an agent by hand.
- `/interspect:interspect-revert <agent>` undoes an exclusion.
- `/interspect:interspect-correction` records a correction.
- `/interspect:interspect-status` shows what is stored.
