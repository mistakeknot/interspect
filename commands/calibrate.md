---
name: calibrate
description: "Frozen: agent scoring and calibration no longer run"
argument-hint: ""
disable-model-invocation: true
---

# Interspect Calibrate

**Frozen.** Agent scoring and the routing, threshold and delegation calibration files it wrote are switched off, because the evidence behind it was too weak to choose reviewers with. Run nothing and write nothing. Tell the user this command is frozen and that stored data is kept.

Existing calibration files are kept and still readable.

What still works:

- `/interspect:interspect-override <agent>` excludes an agent by hand.
- `/interspect:interspect-revert <agent>` undoes an exclusion.
- `/interspect:interspect-correction` records a correction.
- `/interspect:interspect-status` shows what is stored.
