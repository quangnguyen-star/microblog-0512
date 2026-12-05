# Authoring QA scenario suites (`qa/suites/*.json`)

This is the guide for the **coding worker** who writes a suite. The QA runner is
**model-free**: it only *runs* the JSON you commit and can't improvise around a
malformed or misjudged suite. So the suite has to be right on paper. This doc is
the how-to; the QA runner's own validator is the authority on the schema. When
this doc and the validator disagree, the validator wins.

> Ships as `qa/SUITES.md` in the app-under-test repo.
> Suites live at `qa/suites/<feature>.json`; one file per feature, growing the set.

---

## 0. The three rules to know first

The QA runner's validator is **default-deny**: a scenario that breaks rule 2 is
rejected before the browser opens.

1. **Epic QA sets `config.base_url` itself.** It starts the app and points the
   suite at it, whatever `base_url` says. Use relative paths in `navigate` and
   `api_path`.
2. **Assertions must be owned-data by form.** You may only assert on state *your run
   created*, never global state. The two forms that can express global state are
   constrained: **`text_present` must contain a namespace marker** (`{{run_id}}` or
   the namespace `tag`) — a bare literal like `"No items yet"` is rejected as
   possibly-global; and **`owned_count` must carry an `owned_tag` scoped to the
   namespace** (referencing `{{run_id}}`/`tag`) plus a `count`. To assert generic or
   empty-state UI text, don't use `text_present` — assert a **specific element** with
   `visible`/`hidden` (owned-data by form) or use `owned_count: 0`.
   `url_contains`/`value_equals`/`visible`/`hidden` are owned-data by form already.
3. **The data a scenario starts from comes from the app's `QA_SEED_CMD`** (§5).
   Never assume ambient data. Nothing reads or writes the database during a test.
   A scenario that sets `"session": true` starts **already signed in** as the
   `$QA_LOGIN_EMAIL` user, through the app's `QA_LOGIN_CMD`: give it no sign-in
   steps. A journey only a role can do (an admin page) sets `"session": "<role>"`
   instead (e.g. `"admin"`: a-z, 0-9, `_`, `-`): it starts signed in as that
   role's own user, `$QA_LOGIN_EMAIL_<ROLE>` (e.g. `QA_LOGIN_EMAIL_ADMIN`). An app with no sign-in has no session: every
   scenario leaves `session` out. In an app with sign-in, only a scenario that tests sign-up, sign-in or
   sign-out itself leaves `session` out: it starts signed out, and it may fill a password on the app's
   sign-in or sign-up page and call the app's own auth API, as a user it creates
   with generated values (`{{run_id}}`) or one `QA_SEED_CMD` printed (`QA_SEED_*`).
   A scenario acts only as the session user. What other users did before this
   stage is created by `QA_SEED_CMD`; a scenario never signs another user in.
   `setup` only does the session user's own preparation through the app's API.

Two more structural rules the schema enforces per step: an `assert` step **must**
have `expected`; an `action` step **must not**; a `shell` step **must** name a
`script`.

---

## 1. File shape

```jsonc
{
  "schema_version": "1.1.0",              // always include; required for new suites (see below)
  "run_id": "<feature-slug>",             // stable id for the suite
  "config": {
    "base_url": "http://localhost:3000",  // epic QA replaces it (rule 1)
    "parallelism": 4,
    "video": "fail",                      // "all" | "fail" | "off"
    "default_timeout_ms": 15000
  },
  "namespace": {                          // isolates this run's data (rule 2/3)
    "run_id": "<feature-slug>",
    "email": "qa+<feature-slug>@<domain>",
    "tag": "QA RUN <feature-slug>"        // human-visible marker on seeded entities
  },
  "scenarios": [ /* see §3 */ ]
}
```

At run time the coordinator mints a **fresh unique `run_id`** and re-namespaces
everything, so two QA runs never collide — the ids you write are just stable
defaults. Scenarios of one run share the app and its database (§2, Targets). Any
`_about`/`_note` string field you add is ignored by the loader; use them to
document intent (JSON has no comments).

**`schema_version`:** always write `"schema_version": "1.1.0"` in every new suite.
The engine tolerates a missing value (treated as `"1.0.0"`, with a run warning),
but new suites must carry it. Wrong values (e.g. `2`, `"9.9"`) are rejected and
fail the run.

---

## 2. The building blocks

### Steps

Each step is `{ "kind", "op", "intent", ... }`. `intent` is a human-readable line
used for audit and bad-scenario routing — write it like a test-case title.

**Action ops** (`kind: "action"`):

| op          | fields                              | does |
|-------------|-------------------------------------|------|
| `navigate`  | `url` (relative to `base_url`)      | go to a route |
| `click`     | `target`                            | click a resilient locator |
| `fill`      | `target`, `value`                   | type into a field |
| `select`    | `target`, `value`                   | pick a select option |
| `press`     | `key`                               | keyboard key (e.g. `"Enter"`) |
| `shell`     | `script`, `args?`, `capture?`       | run a pre-registered `qa/scripts` script for namespaced setup (seed/state-check) — see §5 |
| `api`       | `method`, `api_path`, `body?`, `body_capture?`, `headers?`, `status?`, `capture?` | make an HTTP call to the app; JSON response feeds `capture` — see §5.1 |
| `transform` | `from_capture?`, `expr`, `vars?`, `capture` | run a jq expression over captured data; produces new captures — no HTTP — see §5.2 |

`value` (and shell `args`) support interpolation: `{{run_id}}`,
`{{<name>}}` (a bare token naming an earlier `capture`), and `{{secret:<name>}}`.

**The only secrets a run has are `QA_BASE_URL`, `QA_LOGIN_EMAIL` and the
`QA_SEED_<KEY>` ids.** The data a scenario starts from, and anything another user did, comes from
`QA_SEED_CMD`; `setup` only does the session user's own preparation through the
app's API. New users and passwords appear only in a test of sign-in, sign-up or
sign-out. Never invent a secret name:
a `{{secret:…}}` the run does not have fails the scenario. Use a password or the
sign-in UI only in a scenario that tests sign-in, sign-up or sign-out itself (no
`"session": true`), and then with a user it created with generated values
(`{{run_id}}`) or one `QA_SEED_CMD` printed (`QA_SEED_*`).

**Assert op** (`kind: "assert"`, `op: "assert"`, requires `expected`): see §4.

### Targets — resilient locators only (no CSS/XPath)

```jsonc
{ "by": "role", "role": "button", "name": "Publish", "exact": false, "nth": 0 }
```

`by` ∈ `role | label | placeholder | text | testid`. `by: "role"` **requires**
`role`. `name` is the accessible name / label / text. `nth` picks one of several
matches by position: use it only where this scenario fixes the order, such as the
confirm button of the dialog it just opened.

**Act on your own row, never by position.** QA runs the scenarios at the same time,
in up to four groups. Each group runs its own `QA_SEED_CMD`, and all of them use one
app and one database. So a list (an admin table, a requests page) also shows rows
that other scenarios and other seed calls made, in any order, and they change while
you test. A target on a list row must name that row: a test id that carries the id
the hook printed (`reject-request-{{secret:QA_SEED_REJECT_RENTAL_ID}}`) or an id you
captured (`equipment-row-{{item_id}}`), or the seeded name the hook printed
(`{{secret:QA_SEED_<KEY>}}`). Never use `nth` on a list, except in the last case
below. Never make the seed fix the order (oldest, newest, sorts first) so that a
position lands on your row: every other seed call does the same. If the row's button
has no target of its own, narrow the list to your row first with the page's search or
filter on its seeded name. If nothing on the page narrows it to your row alone, click
it through the screen with the narrowest target the surface gives, even a position,
and name the missing per-row test id (for example `reject-request-<id>`) in your
hand-off.

These map to Playwright's accessible locators — this is why the
coordinator freezes the **QA-observable surface** (routes + element roles/names/
labels) as part of the contract: your `target`s must match exactly what the UI
worker builds.

---

## 3. A scenario

```jsonc
{
  "name": "Publishing a job shows it in the list",
  "tags": ["APP-12", "AC-1", "publish"],
  "session": true,                          // signed in as $QA_LOGIN_EMAIL (rule 3);
                                            // "admin": as the admin role's user
  "setup":  [ /* the session user's own preparation, through the app's API */ ],
  "steps":  [ /* the actual user flow + assertions */ ]
}
```

No `teardown` is needed: the QA database is dropped after the run. Epic QA runs
no leases.

---

## 4. Assertions — assert the *outcome*, not mere presence

`visible`/`hidden` are for **preconditions**, and `visible` may also wait for a
background job's finished state (see Background jobs below). Every behavior's *primary*
assertion must be an observable outcome:

| kind          | fields                        | asserts |
|---------------|-------------------------------|---------|
| `url_contains`| `url` (substring)             | navigation happened |
| `text_present`| `text` (must contain `{{run_id}}`/`tag`) | *our* text/label appeared |
| `value_equals`| `target`, `value`             | a field holds a value |
| `owned_count` | `owned_tag` (namespace-scoped), `count` | N of **our** rows exist (counts every matching row in the run, including rows other scenarios left; prefer an `api` read of the ids this scenario created) |
| `visible`/`hidden` | `target`                 | precondition, or a job's finished state |
| `capture_equals` | `capture_name`, `value`    | a previously captured value equals the expected string |

**AI features: test the app, not the model.** A scenario must not pass or fail on
what a language model writes or decides. You may drive an AI feature, for example
send the chat a message. Assert only what the app's own code guarantees: a reply
arrived, the screen shows what the API returns, a record the app's code writes
exists. Never assert the model's wording, a name it picks, or that it finishes
within a time limit (a wait's `timeout_ms` only says how long QA waits: give it one
that covers the slowest reply, as for a background job). Data the scenario needs (a
course or space to open) comes from the ids `QA_SEED_CMD` printed, or is created
through the app's API in `setup`. Never ask the model to create it. A condition such
as "web search is off" is set by `QA_SEED_CMD`, or by `setup` when it is the session
user's own setting. If neither can set it, leave the scenario out and say so in your
hand-off. Never assume it of the QA environment.

Do not use `visual_match`, `style_match` or `style_audit`: an epic QA run has no design
prototype URL, so such a step errors.

**Quality bar** (the coordinator puts this in your ticket — build to it):

1. **Drive the real flow** — navigate/click/fill/select/press the actual controls
   as a user would. "The component renders" is not a test.
2. **Assert each outcome** with an observable form above — not just `visible`.
3. **Verify the backend effect** — a control that renders but fires no request (or
   fires one that doesn't change server state) must FAIL. Read the effect back with
   an `api` step as the session user (§5.1), `capture` a field and assert on it,
   after asserting the UI outcome. This is how dead buttons get caught.

**How many scenarios.** Write one scenario per stage of each user journey the
epic delivers. A stage is a user goal with a result you can check, whose starting
state can be seeded on its own (for example: approve the message, then approve the
week's plan). Keep a stage's navigation and form steps together; opening a dialog or
picking an option is not a stage, and neither is an intermediate save inside one goal.
There is no fixed number: count the stages. Cover each stage's happy path; include a
refusal or a limit only when its acceptance criterion explicitly requires it, through
the screen when there is one, with an `api` read-back. Do not add scenarios for detail
nobody asked for.

**A useful scenario:**

1. **Fails if its feature breaks.** Its main check is a result: a state, a stored
   value, a refusal. Never only that something is visible or that a list exists.
2. **Can be trusted.** It uses only data it created or `QA_SEED_CMD` created for it.
3. **Goes through the screen** the person uses, where the feature has one, and
   reads the stored result back with an `api` step.
4. **Names what it covers.** Its `tags` hold the key of the card that built the
   feature (for example `"GEV-18"`, never the epic's own key) and the acceptance
   criterion (for example `"AC-2"`). QA reruns a passed scenario only when that
   card's code changes, so a wrong or missing key costs a rerun every time.
5. **Is short:** 6 to 12 steps (actions and assertions in `steps`). Do not pad a
   scenario or invent a stage boundary just to meet the range.
6. **Sits in the epic's flow.** The first stage starts where the epic's journey
   starts; each later stage starts from the state the previous stage ends in
   (seeded by `QA_SEED_CMD`) and ends in the state the next stage starts from; the
   last stage checks the epic's final result.

**Background jobs.** When a stage starts a job that a screen shows, wait on that
screen for the job's finished state with a `visible` or `text_present` assert.
Wait on the finished state, never on a fixed time. On a screen, the assert that
shows the finished state is the wait: give it a `timeout_ms` that covers the job.
A job with no screen is polled through its API. Use each label, placeholder and
test id exactly as the app's code writes it. Never accept "queued" or "running".
Then check the job's result as an outcome and read it back with an `api` step.

**Scenario shape.** Each scenario tests one stage of one journey, on its happy
path (plus the refusals its acceptance criteria require), and never chains separate journeys: a failing step hides
every step after it, so a chain shows one failure per run where separate scenarios
show them all. When a journey passes through several users (request → accept →
approve), give each stage its own scenario: the signed-in session user
(`"session": true`) acts at that stage, and `QA_SEED_CMD` (§5) creates what the
other users did before it (for example a handoff already requested and accepted,
waiting for the session user to confirm). The data a scenario starts from, and anything another user did, comes from
`QA_SEED_CMD`; `setup` only does the session user's own preparation through the
app's API. New users and passwords appear only in a test of sign-in, sign-up or
sign-out.

---

## 5. Seed data and `shell` scripts

The data the tests start from comes from the app's seed hook, not from a script:
`QA_SEED_CMD` in fleet.conf prepares the data the tests start from. QA runs it
before the tests, in the app's checkout and outside the app's container, with
the app's own env: when the app uses Postgres, `DATABASE_URL` is a QA database
emptied for this QA run. When the app runs in a container (compose.yaml), run
the seeding inside it, e.g. `docker compose exec -T app node dist/qa-seed.js`.
QA runs it once for each group of scenarios, at the same time, and again before
a retry: each call creates new test data (emails `qa+<QA_RUN_ID>…`, tag
`QA RUN <QA_RUN_ID>`) and never assumes an empty database. Print one JSON object
of the ids the tests need (`{"product_id":
"…"}`), single-line values, and nothing else on stdout. Suites read each id as
`{{secret:QA_SEED_<KEY>}}`, scripts as `$QA_SEED_<KEY>`. Here QA_RUN_ID is the
QA run's id, not the suite's `{{run_id}}`: a suite finds seeded data only by the
ids the hook prints (`{{secret:QA_SEED_<KEY>}}`), never by `{{run_id}}` or its
tag. No tear-down: the QA database is dropped after the run. The seeding itself
uses the app's own runtime and database library: when the app runs in a
container, its dependencies are only inside it; never rely on `psql` on the
host. Start from
/app/qa/examples/seed.sh.

A `shell` step runs one **pre-registered script** under `qa/scripts/`, never an
arbitrary command line. A script may only act on **synthetic, namespaced** entities
(`qa+<run_id>@…`, tag `QA RUN <run_id>`); write it so it can never touch a real
user. The script inherits the suite run's namespace by env (`QA_RUN_ID`, the
suite's `{{run_id}}` and not the seed hook's, `QA_TAG`, `QA_BASE_URL`) and calls
the app's own API.
A script runs in the QA runner's container, not the app's: it has `sh`, `bash`, `curl`, `python3` and `jq` (no `node`, `npm`, `npx` or app dependencies), and of the run's settings it gets `QA_RUN_ID` (the suite's `{{run_id}}`), `QA_TAG`, `QA_BASE_URL`, `QA_EMAIL` (the suite's namespaced user) and `QA_LOGIN_EMAIL`, the user the `"session": true` scenarios are signed in as, when a session was minted — seed that user's data with it — and the `QA_SEED_*` ids the seed hook printed (the only way to find its data); no App .env value, no secret.
The browser's session is not a script's job: a `"session": true` scenario is signed in by `QA_LOGIN_CMD` (rule 3). What other users did before this stage is created by `QA_SEED_CMD`; a script never signs another user in. Never print a session, cookie or token.

No teardown is needed: the QA database is dropped after the run.

Rules the runner/validator enforce (a violation is `bad_scenario`, never a gate):

- **`script` is a plain basename** under `qa/scripts/` — no `/`, no `..`, no
  absolute path. A missing script ⇒ `bad_scenario`.
- **The script is namespaced by env**: it receives `QA_RUN_ID`, `QA_TAG` (`QA RUN
  <run_id>`), `QA_BASE_URL`, and `QA_EMAIL` (the run's namespaced address: the
  suite's `{{account}}` when one is given, else `qa+<run_id>@…`; it is not the
  `$QA_LOGIN_EMAIL` user `QA_LOGIN_CMD` signed the run in as, which a script gets
  as `QA_LOGIN_EMAIL` when a session was minted). Write
  scripts so they only ever touch this run's synthetic data — never a real user.
- **`args` interpolate** `{{run_id}}` / `{{<capture-name>}}` / `{{secret:…}}` like
  `value`. The only secrets are `QA_LOGIN_EMAIL`, `QA_LOGIN_EMAIL_<ROLE>` for a role session, and `QA_SEED_<KEY>` (§2).
- **stdout may be JSON** to feed `capture` (as above). A non-zero exit fails the
  step (in `setup` that's a precondition `error`; in `steps` it **gates**), and
  the script's last stderr line is surfaced in the verdict. A step is killed at
  its `timeout_ms`.

Keep scripts idempotent and namespaced.

---

## 5.1 Direct API calls via the `api` op

When a step just needs a round-trip to the app's own API — no DB access, no shell
script — use the first-class `api` op instead of a `qa/scripts` wrapper. It hits the app's
own API relative to `base_url` (the runner refuses an absolute URL with a host),
sets `Content-Type: application/json` when a `body` is present, and feeds the JSON
response into `capture`. `api_path`, `body` values, and `headers` values
interpolate `{{run_id}}` / `{{<capture-name>}}` / `{{secret:<name>}}` like `value`
(the only secrets are `QA_LOGIN_EMAIL`, `QA_LOGIN_EMAIL_<ROLE>` and `QA_SEED_<KEY>`, §2).
When `status` is omitted, any non-2xx response fails the step; set `status` (100–599)
to assert the response carries that exact code — which also bypasses the non-2xx
guard, so a suite can deliberately test that the API rejects a bad request (e.g.
`"status": 400`). A captured value can then be asserted with `capture_equals`:

```jsonc
// create an item we own through the app's API, capture its id and echoed status
{ "kind": "action", "op": "api", "intent": "create an item tagged with our run",
  "method": "POST", "api_path": "/api/items",
  "body": { "name": "QA RUN {{run_id}} item" },
  "capture": { "item_id": "$.id", "status": "$.status" } }

// assert the server created it in the state we expect
{ "kind": "assert", "op": "assert", "intent": "the new item is a draft",
  "expected": { "kind": "capture_equals", "capture_name": "status", "value": "draft" } }
```

---

## 5.2 Reshaping captures with the `transform` op

Sometimes a later `api` step needs a value derived from an earlier response — the
active IDs out of a list, a subset reshaped into a request body. The `transform`
op runs a **jq** expression over captured data with no HTTP and no browser: the
value of `from_capture` is JSON-encoded and piped to jq as stdin, each entry of
`vars` is passed as `--argjson <name> <json>` (jq reads it as `$name`), and the jq
result feeds `capture` (usually `"$"` for the root). An `api` step can then send a
captured value verbatim as its request body via `body_capture` (mutually exclusive
with `body`; it sets `Content-Type: application/json` automatically). The
fetch → filter → POST pattern:

```jsonc
// fetch items, filter active ones, POST the batch
{ "kind": "action", "op": "api", "intent": "fetch items",
  "method": "GET", "api_path": "/api/items", "capture": { "items": "$.items" } }

{ "kind": "action", "op": "transform", "intent": "extract active IDs",
  "from_capture": "items", "expr": "[.[] | select(.active == true) | .id]",
  "capture": { "active_ids": "$" } }

{ "kind": "action", "op": "transform", "intent": "build batch body",
  "expr": "{ ids: $ids }", "vars": { "ids": "active_ids" },
  "capture": { "patch_body": "$" } }

{ "kind": "action", "op": "api", "intent": "patch active items",
  "method": "POST", "api_path": "/api/items/batch", "body_capture": "patch_body" }
```

`from_capture` and every `vars` value must be a capture an **earlier** step
produced (the validator rejects a dangling one as `bad_scenario`, like any other
capture). jq must be on the runner's PATH; if it is missing the step routes to
`bad_scenario`, never a gate.

---

## 6. Before you commit — self-check

- [ ] Every `owned_count` has a namespace-scoped `owned_tag` + `count`, and every
      `text_present` carries a `{{run_id}}`/`tag` marker; assert generic/empty-state
      text via a specific-element `visible`/`hidden` or `owned_count: 0` instead.
- [ ] Starting data comes from `QA_SEED_CMD`; scenarios that need a user set
      `"session": true` and have no sign-in steps.
- [ ] One short scenario (6 to 12 steps) per journey stage, happy path, tagged with
      its ticket key and acceptance criterion; its main check is a result, read back
      with an `api` step; a background job is waited for on the screen.
- [ ] Every behavior's primary assertion is an outcome (text/value/url/count/
      server-state), not just `visible`.
- [ ] At least one assertion verifies the **backend effect** via an `api` readback.
- [ ] `target`s use `role`/`label`/`placeholder`/`text`/`testid` matching the frozen
      QA-observable surface — no CSS/XPath.
- [ ] Every `api` step sets both `method` and `api_path`; a `body_capture` names a
      capture an earlier step produced (and is never paired with `body`).
- [ ] Every `transform` step has an `expr`, and its `from_capture` plus all `vars`
      values reference captures earlier steps produced; `expr` is valid jq.
- [ ] Every `capture_equals` `capture_name` references a capture a prior step produced.

A copy-pasteable, schema-valid starting point lives beside this file:
**`SUITES.example.json`**. Copy it into `qa/suites/<feature>.json`, retarget the
`base_url`/routes/element names, and replace the `REPLACE:`-marked placeholders.
The data it starts from comes from `QA_SEED_CMD` (§5): start from
**`/app/qa/examples/seed.sh`**.

---

## 7. No sign-in or onboarding preludes

Do not write sign-up or onboarding preludes: in an app with sign-in a scenario
starts signed in (`"session": true`) on data `QA_SEED_CMD` made.

---

## 8. API testing — the `api` → `transform` → `capture_equals` chain

§5.1 and §5.2 introduce the `api` and `transform` ops for setup; this section is
the end-to-end view — testing a slice of the product's own HTTP API directly, no
browser, and asserting on what it returns. Use API-only scenarios for features with
no user screen; for a feature with a screen, use these patterns for setup and for
reading the result back.

**`api` vs `shell` — which to reach for.** Use an `api` step for a structured HTTP
check: GET a resource and assert a field, or chain a few calls where each uses the
last one's response. It needs no bash file and interpolates the run's tokens for
you. Reach for a `shell` script instead when you need something HTTP alone can't
do, such as multi-step logic over the app's API. Rule of thumb: a plain API
round-trip is an `api` step.

**The chain.** An `api` step captures a response field, a `transform` step
reshapes it with jq, and the next `api` step sends the result — so a suite can
fetch, filter, and act without leaving the JSON layer. A worked example (read the
items of the project `QA_SEED_CMD` created, activate the active ones, assert the
outcome):

```jsonc
// 1. (QA_SEED_CMD printed {"project_id": "…"}, read as {{secret:QA_SEED_PROJECT_ID}})

// 2. GET the project's items; capture the list and the echoed id
{ "kind": "action", "op": "api", "intent": "read the project's items",
  "method": "GET", "api_path": "/api/projects/{{secret:QA_SEED_PROJECT_ID}}/items",
  "capture": { "items": "$.items", "project_id": "$.id" } }

// 3. assert the API answered for the seeded project (capture_equals on a body field)
{ "kind": "assert", "op": "assert", "intent": "the items are the seeded project's",
  "expected": { "kind": "capture_equals", "capture_name": "project_id",
                "value": "{{secret:QA_SEED_PROJECT_ID}}" } }

// 4. filter the list to the active ids, reshaped into a request body
{ "kind": "action", "op": "transform", "intent": "build the activate batch body",
  "from_capture": "items", "expr": "{ ids: [ .[] | select(.active) | .id ] }",
  "capture": { "activate_body": "$" } }

// 5. POST that captured body verbatim via body_capture
{ "kind": "action", "op": "api", "intent": "activate the selected items",
  "method": "POST",
  "api_path": "/api/projects/{{secret:QA_SEED_PROJECT_ID}}/items/activate",
  "body_capture": "activate_body", "capture": { "activated_count": "$.count" } }

// 6. assert the server activated the number we sent
{ "kind": "assert", "op": "assert", "intent": "one item was activated",
  "expected": { "kind": "capture_equals", "capture_name": "activated_count",
                "value": "1" } }
```

`capture_equals` coerces the captured value to a string before comparing, so a
numeric field like `count` matches `"value": "1"`.

**Status handling.** An `api` step checks its own response status — any non-2xx
gates the step automatically, so a healthy GET needs no separate assertion. To
test an error path on purpose (a missing resource, a rejected body), set
`status: N` (100–599) on the step: it pins that exact code and bypasses the
non-2xx guard, so `"status": 404` makes "not found" the expected outcome rather
than a failure.

**`body_capture`.** An `api` step sends JSON one of two ways — an inline `body`
(whose string values interpolate the run's tokens) or `body_capture`, the name of
a capture (usually one a `transform` just built) forwarded as the request body
verbatim. The two are mutually exclusive, and either sets
`Content-Type: application/json`.

**Auth.** In a `"session": true` scenario an `api` step sends the session's
cookies, so it acts as the signed-in user; it needs no token. Header and
`api_path` values interpolate `{{run_id}}` / `{{<capture-name>}}` / `{{secret:…}}`
just like `value`. The only secrets are `QA_LOGIN_EMAIL`, `QA_LOGIN_EMAIL_<ROLE>` for a role session, and `QA_SEED_<KEY>` (§2).
A scenario acts only as the session user; what another user did before it comes
from `QA_SEED_CMD`.

**Framing headers on preview URLs.** A preview URL (`https://<id>.devfab.ai`)
goes through devfab's edge. When the request is NOT for a frame, the app's own
`X-Frame-Options` and CSP `frame-ancestors` pass through untouched, so assert them
as the app sends them. Do not send `Sec-Fetch-Dest: iframe` in a framing check:
that is the Browse-tab path, where the edge sets `frame-ancestors https://<devfab
domain>`. The edge also always empties `X-Fleet-*` request headers, so a suite must
not rely on them.

**`transform` / jq patterns.** `expr` is an ordinary jq program over the
`from_capture` stdin; the common shapes:

- **map** — `[ .[] | .id ]` (pull one field off every row)
- **filter** — `[ .[] | select(.active) ]` (keep the rows you want)
- **reduce** — `reduce .[] as $r (0; . + $r.amount)` (fold to a scalar)
- **multi-capture via `vars`** — inject several earlier captures as jq args:
  `"expr": "{ ids: $ids, tag: $tag }", "vars": { "ids": "active_ids", "tag": "run_tag" }`.
  Each `vars` entry maps a jq `$name` to the **capture key** whose value is passed
  in with `--argjson` — so `$ids` is the value captured under `active_ids`, not a
  second jq expression.

**Owned-data.** `capture_equals` is owned-data by form (rule 2): the value it
checks was produced by an `api`/`shell`/`transform` step **in this same run**, so
it can never assert on global state. Its `value` interpolates `{{run_id}}` and the
seed ids, so you compare against your own data as in step 3 above.

---

## 9. External services

Epic QA runs no stubs. The app calls whatever its env points at (an LLM, mail,
payments). Assert what the user sees, never stub the service.

---

## 10. The authoring loop (read this first if you are the agent writing the suite)

You can check almost everything about a suite before it runs. Do.

**1 — Know what *should* happen.** Read the ticket and the frozen contract. This is
the one part no tool supplies: the DOM shows what the page *does*, never what it
*ought* to do. If the intended behaviour is genuinely unclear, ask — a suite that
asserts the wrong outcome is worse than no suite, because it makes the gap
invisible.

**2 — Take the locators from the contract.** Use the roles, labels and test ids the
frozen contract names, or read them from the source. `Target.by` accepts `role` /
`label` / `placeholder` / `text` / `testid`. Keep those names stable in the app.

**3 — Draft the suite**, terse. The runner fills default timeouts and retry
signatures, so leave them out, except on a background job's finished-state assert,
where `timeout_ms` must cover the job.

**4 — Validate until clean.** Run the QA runner's own validator on each suite file
you changed:

```
PYTHONPATH=/app/runner_qa python -m qa_suite.cli validate qa/suites/<feature>.json
```

It catches what a real run would reject: the rule 2 refusals, unresolvable
`{{captures}}`, unregistered `shell` scripts. Fix and re-run until it is clean.

### The self-check before you submit

- Does every scenario drive the real flow, or does it stop at "the component renders"?
- Would this suite **fail** if the feature broke? If not, it is a presence check (§4).
- Is every assertion owned-data by form — your `{{run_id}}`, your tag, your captured id?
- Does every click, fill or select on a list row name your row (its id or seeded name),
  never a position, unless nothing on the page narrows the list to your row and your
  hand-off names the missing test id?
- Does every check hold whatever a language model writes or decides?
- Did you assert the **backend effect**, not just the UI (§4 quality bar)?

---

## 11. For the login card: the `QA_LOGIN_CMD` hook

A suite writer does not write this hook. It is here so the login card and this
guide say the same thing. QA_LOGIN_CMD mints a session directly for the user in
$QA_LOGIN_EMAIL: create that user if it doesn't exist (through the app's own
code or database), issue a session with the app's own session/token code, and
print the Playwright storageState (cookies and/or localStorage) holding it. It
must not log in through a password or the UI and must not need any secret or
env value the running app does not already have from its App .env, and no
password. Start from /app/qa/qa-login.example: copy it to
bin/qa-login, set QA_LOGIN_CMD=bin/qa-login in fleet.conf, and fill in only its
mint_session function and its two settings. mint_session runs where QA runs the
app, with only what the running app has: its runtime dependencies, not
devDependencies, and nothing npx or pip has to download (the template refuses
npx, tsx, ts-node, dlx and pip install). bin/qa-login runs in the app's
checkout, outside the app's container, where the app's dependencies are not
installed: when the app runs in a container (compose.yaml), run the mint inside
it, e.g. `docker compose exec -T app node dist/qa-mint.js "$QA_LOGIN_EMAIL" "${QA_LOGIN_ROLE:-}"` (an env var does not reach a container: pass the role as an argument).
Set QA_SESSION_CHECK in fleet.conf to a path that answers 2xx with the
signed-in user's email only when signed in (e.g. /api/auth/me): QA checks the
session with it before any test runs.
A scenario that sets "session": "<role>" (e.g. "admin") is signed in as that
role's own user: QA runs QA_LOGIN_CMD once more with QA_LOGIN_ROLE=<role> and
that user in $QA_LOGIN_EMAIL; give that user that role through the app's own
code; the default user (no QA_LOGIN_ROLE) gets no special role. Set QA_SESSION_CHECK_<ROLE> (e.g. QA_SESSION_CHECK_ADMIN) to a path that
answers 2xx only for a user holding that role (e.g. an admin-only API): QA
checks each role's session with it before any test runs.
