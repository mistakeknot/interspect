---
name: interspect-health
description: Evidence store diagnostics — manual corrections, stored history, DB health
disable-model-invocation: true
---

# Interspect Health

Diagnostics for Interspect's evidence store.

**Automatic collection is frozen.** No hook records sessions or agent dispatches, or copies kernel events. Manual corrections still work. Never report a frozen channel as a fault or suggest repairing its hook.

## Locate Library

```bash
# Prefer own copy, fall back to Clavain cache, then monorepo dev path
INTERSPECT_LIB="${CLAUDE_PLUGIN_ROOT}/hooks/lib-interspect.sh"
if [[ ! -f "$INTERSPECT_LIB" ]]; then
    INTERSPECT_LIB=$(find ~/.claude/plugins/cache -path '*/interspect/*/hooks/lib-interspect.sh' -o -path '*/clavain/*/hooks/lib-interspect.sh' 2>/dev/null | head -1)
fi
if [[ -z "$INTERSPECT_LIB" || ! -f "$INTERSPECT_LIB" ]]; then
    echo "Error: Could not locate hooks/lib-interspect.sh" >&2
    exit 1
fi
source "$INTERSPECT_LIB"
_interspect_ensure_db
DB=$(_interspect_db_path)
```

## Channel Diagnostics

Check what is stored and what arrived in the last 7 days:

### Session Tracking

```bash
SESSION_COUNT_7D=$(sqlite3 "$DB" "SELECT COUNT(*) FROM sessions WHERE start_ts > datetime('now', '-7 days');")
DARK_COUNT=$(sqlite3 "$DB" "SELECT COUNT(*) FROM sessions WHERE end_ts IS NULL AND start_ts < datetime('now', '-24 hours');")
TOTAL_SESSIONS=$(sqlite3 "$DB" "SELECT COUNT(*) FROM sessions;")
LAST_SESSION=$(sqlite3 "$DB" "SELECT MAX(start_ts) FROM sessions;")
```

Status: always **FROZEN**. Nothing records sessions, so no recent rows is expected.

### Agent Dispatches

```bash
DISPATCH_7D=$(sqlite3 "$DB" "SELECT COUNT(*) FROM evidence WHERE event = 'agent_dispatch' AND ts > datetime('now', '-7 days');")
LAST_DISPATCH=$(sqlite3 "$DB" "SELECT MAX(ts) FROM evidence WHERE event = 'agent_dispatch';")
```

Status: always **FROZEN**. Nothing records dispatches, so no recent rows is expected.

### Correction Signals

```bash
CORRECTION_7D=$(sqlite3 "$DB" "SELECT COUNT(*) FROM evidence WHERE event = 'override' AND ts > datetime('now', '-7 days');")
CORRECTION_TOTAL=$(sqlite3 "$DB" "SELECT COUNT(*) FROM evidence WHERE event = 'override';")
LAST_CORRECTION=$(sqlite3 "$DB" "SELECT MAX(ts) FROM evidence WHERE event = 'override';")
```

Status logic:
- **OK**: >= 1 correction in last 7 days
- **WARN**: corrections exist but none in last 7 days
- **INACTIVE**: no corrections ever recorded

### DB Health

```bash
DB_SIZE=$(stat -c %s "$DB" 2>/dev/null || stat -f %z "$DB" 2>/dev/null || echo "unknown")
EVIDENCE_COUNT=$(sqlite3 "$DB" "SELECT COUNT(*) FROM evidence;")
WAL_MODE=$(sqlite3 "$DB" "PRAGMA journal_mode;")
INTEGRITY=$(sqlite3 "$DB" "PRAGMA integrity_check;" | head -1)
```

## Report Format

```
## Interspect Health Report

### Signal Channels
| Channel | Status | Last 7d | Total | Last Event |
|---------|--------|---------|-------|------------|
| Session tracking | FROZEN | {count} | {total} | {last} |
| Agent dispatches | FROZEN | {count} | {total} | {last} |
| Correction signals | {OK/WARN/INACTIVE} | {count} | {total} | {last} |

### Stored Sessions With No Recorded End
{dark_count} (started > 24h ago).
{if dark > 0: "These crashed, were killed, or were open when collection was frozen. Their evidence is still counted."}

### Database
- Size: {db_size} bytes
- Total evidence: {evidence_count} events
- Journal mode: {wal_mode}
- Integrity: {integrity}

### Recommendations
{Generate recommendations based on findings:
- If correction signals are INACTIVE: "Run /interspect:interspect-correction to generate correction signals"
- If DB integrity fails: "Database corruption detected — keep a copy of the file before any repair"
- Otherwise: "The store is healthy. Record corrections with /interspect:interspect-correction."}
```

## Skill Signal Coverage (`--source-kind=skill`)

When `--source-kind=skill` is passed, diagnose the skill-calibration channels
instead of (or in addition to) the agent channels.

```bash
# Skill evidence ingestion
SKILL_EV_7D=$(sqlite3 "$DB" "SELECT COUNT(*) FROM evidence WHERE source_kind='skill' AND ts > datetime('now','-7 days');")
SKILL_WATERMARK=$(sqlite3 "$DB" "SELECT MAX(last_skill_audit_ts) FROM sessions;")

# Per-signal coverage (which collectors are populating skill_signals)
SIGNAL_COVERAGE=$(sqlite3 -separator ' | ' "$DB" "
  SELECT signal_kind, COUNT(*) AS rows, COUNT(DISTINCT skill_name) AS skills,
         MAX(observed_at) AS last
  FROM skill_signals
  GROUP BY signal_kind;")

# Dark skills: invoked (evidence) but no signals collected yet
DARK_SKILLS=$(sqlite3 "$DB" "
  SELECT COUNT(DISTINCT e.source) FROM evidence e
  WHERE e.source_kind='skill'
    AND NOT EXISTS (SELECT 1 FROM skill_signals s WHERE s.skill_name = e.source);")

# Goal classification coverage
GOALS_CLASSIFIED=$(sqlite3 "$DB" "SELECT COUNT(*) FROM skill_goals;")
GOALS_OBSERVED=$(sqlite3 "$DB" "SELECT COUNT(*) FROM skill_goals WHERE classified_from='observed';")
```

Report:
```
### Skill Signal Channels
| Signal | Rows | Skills | Last Event | Status |
|--------|-----:|-------:|------------|--------|
| tokens | … | … | … | {OK if any in 7d} |
| error | … | … | … | … |
| no_redirect | … | … | … | … |
| bead_close | … | … | … | … |

- Skill evidence (7d): {SKILL_EV_7D}; audit watermark: {SKILL_WATERMARK}
- Dark skills (invoked, no signals yet): {DARK_SKILLS}
- Goals classified: {GOALS_CLASSIFIED} ({GOALS_OBSERVED} refined from observed signal mix)
```

Recommendations:
- A signal with 0 rows: expected in a new database. Skill calibration is frozen, so nothing collects skill signals now.
- `tokens` empty but others present: the CASS analytics join (`os/Alwe`) had no data. Nothing collects it now.
- Dark skills: expected while skill calibration is frozen. Do not suggest running a collector.

## Edge Cases

- **No database:** Report "Interspect database not initialized. It will be created automatically on next session start or when running `/interspect:interspect-correction`."
- **No evidence at all:** Normal for a fresh install. Point the user to `/interspect:interspect-correction`.
- **No skill signals:** Expected. Skill calibration is frozen, so none will arrive. Do not suggest waiting or running a collector.
