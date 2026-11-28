# AI File Sorter

Targets a folder and subfolders, uses AI to sort files into folders or flag them for deletion,
managed from a localhost web dashboard. A safety guard layer blocks any move that could cause
errors or corruption.

## Workflow
- **All planning** goes to the `orchestrator` agent (Opus 5.5, medium). Plans live in `.claude/plans/` (local working notes, not published with the repository).
- **All implementation** goes to `executor` agents (Sonnet 5.5, medium), one plan task each.
  Independent tasks (disjoint files) run in parallel; dependent tasks run in order.
- The main session only dispatches, relays, and verifies; it does not plan or implement itself.

## Safety invariants (never violate)
Dry-run by default; deletion is quarantine only; never overwrite; verified copy-then-remove moves;
full undo journal; AI is advisory, the guard layer and user approval decide; dashboard is localhost only.
Dev/tests use temp directories only, never real user folders.
