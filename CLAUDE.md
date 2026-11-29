# Instructions for Claude

## Version

The UI shows `vMAJOR.MINOR.PATCH` next to the logo in the top bar (desktop and phone). The only source is `VERSION`
in `frontend/src/version.ts`.

**Every commit bumps it**, and the bump goes in the same commit. Decide the level yourself by how big the change is
for the people using the app:

* **MAJOR** (`1.4.2` → `2.0.0`): a big change in how the app works or looks: a redesign, a new main area, a
  processing pipeline rebuilt, data migrated in a way that changes behaviour, something removed.
* **MINOR** (`1.4.2` → `1.5.0`): a new feature or a clearly visible improvement: a new option, screen,
  processing step or model, a noticeably better result.
* **PATCH** (`1.4.2` → `1.4.3`): everything else: bug fixes, wording, small UI tweaks, refactors, docs, tests,
  tuning, dependency bumps.

Bumping a level resets the levels below it to 0. If unsure, go with the smaller level.
