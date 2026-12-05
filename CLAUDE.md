# CLAUDE.md

Before authoring or fixing anything under `qa/suites/`, read `qa/SUITES.md` in this
repo first — it is the actual schema (`contract.py` is authoritative if they ever
disagree). Copy `qa/SUITES.example.json` as your starting point rather than writing
a suite from memory. A suite never calls a `/test` route: the run arrives signed in
through `QA_LOGIN_CMD` (fleet.conf), which prints a Playwright storageState.

Do not guess the suite schema from a summary embedded in a system prompt — this
repo ships the real spec at those two paths for exactly that reason.
