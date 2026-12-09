# -*- coding: utf-8 -*-
"""Task Analysis benchmark: synthetic briefs with expected RANGES, offline, heuristic only.

Plain python, no pytest, no network, no model: `python3 tests/task-analysis-benchmark.py`.

Why it exists: the 2026-11-18 evaluation of the heuristic on real tasks (a private record) found six systematic misreadings, AE-01..AE-06. The briefs here are
SYNTHETIC (written for this file, nothing from a real project) and each states what a correct
reading looks like as a range, not a point. A case carries `fixed_by`: the track-E step that makes
it pass. A case whose step has not landed (not in LANDED) is reported as an EXPECTED FAILURE and
is not counted as a failure; once the step is in LANDED the case must pass. Final state: every
step landed, every case passes.

The brief shape mirrors what a studio client sends: a leading `key: value` block
(`acceptance:`, `check:`, `files:`), a blank line, then a `# title` and a body.
"""
import atexit
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, "..", "lib"), os.path.join(HERE, "..", "litellm")]
os.environ.setdefault("PROVIDER_REGISTRY", os.path.join(HERE, "..", "litellm", "providers-registry.json"))
os.environ["FREE_LLM_ETC"] = tempfile.mkdtemp(prefix="ta-bench-etc-")     # never /etc/litellm
atexit.register(shutil.rmtree, os.environ["FREE_LLM_ETC"], ignore_errors=True)
for _key in list(os.environ):
    if _key.startswith("TASK_ANALYSIS_"):
        del os.environ[_key]

import task_analysis as ta                                              # noqa: E402

# The track-E steps whose fixes are in the engine. A case fixed by a step not listed here is an
# expected failure; adding the step id here is the act of declaring "this step landed".
LANDED = {"E-1", "E-2", "E-3", "E-4", "E-5", "E-6", "E-7", "E-8", "E-9", "E-10", "E-11", "E-12",
          "E-13", "E-14", "E-15", "E-16", "E-17", "P8-6"}

CASES = []


def case(cid, task, fixed_by=None, pair_of=None, **expect):
    CASES.append({"id": cid, "task": task, "fixed_by": fixed_by, "pair_of": pair_of, "expect": expect})


def brief(acceptance, files, title, body="", check="python3 -m unittest"):
    head = "acceptance: %s\ncheck: %s\n" % (acceptance, check)
    if files:
        head += "files: %s\n" % ", ".join(files)
    return "%s\n# %s\n\n%s" % (head, title, body)


SEVEN = ["src/app/router.py", "src/app/views.py", "src/app/forms.py", "src/app/models.py",
         "src/app/urls.py", "templates/profile.html", "tests/test_profile.py"]
SIX_ACCEPT = ("the profile page shows the avatar; the avatar upload validates size and type; "
              "the old avatar is removed on replace; the form shows the field errors; "
              "the url is routed under /profile; the tests cover all five.")

# ------------------------------------------------------------------ plain reads that already work
case("small-fix", brief("the last page of the list is not empty any more",
                        ["src/lists/paginate.py"], "Fix the off-by-one in the pagination helper",
                        "The last page repeats the final item when the count divides evenly."),
     scope=(1, 1), complexity=(1, 2), stages=(1, 1), strategy_in={"direct"}, roles_has={"implementer"})
case("doc-update", brief("the install section matches the current command line",
                         ["README.md"], "Update the install section of the readme"),
     task_type_in={"documentation"}, stages=(1, 1), risk=(1, 2), strategy_in={"direct"})
case("payments", "Change how refunds are computed in the billing module so partial refunds keep the tax line.",
     risk=(4, 5))
case("production-migration", "Run the database migration on production and keep a rollback script ready.",
     risk=(3, 5))
case("bulk-rename", "Rename the helper function in every module across the codebase, mechanically.",
     scope=(3, 5))
case("architecture", "Design the architecture of a multi-tenant event pipeline with per-tenant isolation.",
     task_type_in={"architecture"}, complexity=(4, 5), scope=(4, 5))
case("bug-with-tests", "Fix the failing test: the parser crashes on an empty line, regression since the last release.",
     task_type_in={"debugging"}, stages=(1, 1))
case("secrets-token", "Rotate the API token and move the password out of the config file into the secret store.",
     risk=(4, 5))

# ------------------------------------------------------------------ AE-01: scope from the text (E-1)
case("seven-files-front-matter", brief("the profile page lists the avatar", SEVEN,
                                       "Add an avatar to the profile page"),
     fixed_by="E-1", scope=(3, 5))
case("six-paths-in-prose",
     "Move the settings loader out of lib/old/settings.py into lib/core/settings.py, update "
     "lib/core/__init__.py, lib/cli/main.py, lib/web/app.py and tests/test_settings.py to the new import.",
     fixed_by="E-1", scope=(3, 5))
case("one-path-small", "Fix the typo in docs/overview.md", scope=(1, 1), stages=(1, 1))
case("explicit-files-win", brief("x", SEVEN, "Add an avatar"), fixed_by=None,
     context={"affected_files": 1}, scope=(1, 1))
case("bare-names-count",
     "Touch router.py, views.py, forms.py, models.py, urls.py and middleware.py so the new flag is passed through.",
     fixed_by="E-1", scope=(3, 5))
case("version-numbers-are-not-files", "Bump the dependency to 2.3.1 and note 1.0.5 in the changelog entry.",
     scope=(1, 1))

# ------------------------------------------------------------------ AE-02: single stage role (E-2)
case("research-readonly",
     "Research whether the legacy export format can be dropped. Findings only, no code changes.",
     fixed_by="E-2", roles_absent={"implementer"})
case("planning-readonly",
     "Plan the move of the settings screen to the new form components. Deliver the plan only.",
     fixed_by="E-2", roles_absent={"implementer"})
case("review-readonly",
     "Review the diff of the retry change and list what is wrong with it.",
     roles_absent={"implementer"}, roles_has={"reviewer"})
case("research-single-stage-lane",
     brief("a short comparison of the two queue libraries exists", ["docs/queue-comparison.md"],
           "Investigate and compare two queue libraries"),
     fixed_by="E-2", roles_absent={"implementer"})

# ------------------------------------------------------------------ AE-03: word boundaries (E-3)
case("plugin-author",
     brief("the plugin author guide lists the hook order", ["docs/plugins.md"],
           "Describe the hook order for plugin authors"),
     fixed_by="E-3", risk=(1, 3), premium=False)
case("permissions-of-key",
     "The permissions of the API key are too broad: restrict them to read-only for the reporting service.",
     fixed_by="E-3", risk=(4, 5))
case("privilege-escalation", "Close the privilege escalation in the job runner: a worker must not gain root.",
     fixed_by="E-3", risk=(4, 5))
case("sandbox", "Run the untrusted plugin code inside a sandbox with a limited filesystem view.",
     fixed_by="E-3", risk=(4, 5))
case("tokenizer-not-token", "Speed up the tokenizer of the markdown parser by caching the compiled patterns.",
     fixed_by="E-3", risk=(1, 3), premium=False)
case("design-in-small-fix",
     "Nudge the card icon 2px so it matches the design file; a one-line style change.",
     fixed_by="E-3", task_type_not={"planning", "architecture"}, strategy_in={"direct"}, stages=(1, 1))
case("spec-in-file-name",
     brief("the bar stays clear of the handles", ["e2e/narrow-bar.spec.ts", "src/bar.ts"],
           "Keep the docked bar clear of the handles"),
     fixed_by="E-3", task_type_not={"planning", "architecture"})
case("design-review-safe",
     "Hold a design review of the icon spacing and fix the margin on the card header.",
     risk=(1, 3), premium=False)

# ------------------------------------------------------------------ AE-04: non-English flag (E-4)
case("typographic-symbols",
     "Fix the changelog line — the arrow → and the multiplication sign × render wrong in the "
     "release notes template, 2× and 3× appear garbled.",
     fixed_by="E-4", signals_absent={"non_english_text"})
case("ukrainian-flagged",
     "Виправити помилку "
     "в пагінації: остання "
     "сторінка порожня.",
     signals_has={"non_english_text"})

# ------------------------------------------------------------------ AE-06: size in complexity (E-6)
case("big-feature-seven-files-six-items",
     brief(SIX_ACCEPT, SEVEN, "Add an avatar to the profile page",
           "Users can upload an avatar; the page shows it; the old one is removed."),
     fixed_by="E-6", complexity=(3, 5), strategy_not={"direct"})
case("small-fix-unchanged-by-size", brief("the label is aligned", ["src/ui/label.css"],
                                          "Align the label with the input"),
     complexity=(1, 2), strategy_in={"direct"}, stages=(1, 1))
case("many-acceptance-items-alone",
     brief("a is done; b is done; c is done; d is done; e is done; f is done; g is done",
           ["src/a.py", "src/b.py", "src/c.py"], "Ship the three-part change"),
     fixed_by="E-6", complexity=(2, 5))

# ------------------------------------------------------------------ AE-07: one answer for one brief (E-7)
# Equal hit counts used to be broken by `set` order (the string hash): a different type per process.
# Every case here is also run under several PYTHONHASHSEED values by `main` (the seed check).
case("tie-bug-and-guide", "Fix the crash in the loader and update the guide for the loader.",
     fixed_by="E-7", task_type_in={"debugging"})
case("tie-research-and-rename", "Compare the two parsers and rename the loader module to match.",
     fixed_by="E-7", task_type_in={"research"})
case("tie-review-and-doc", "Review the retry change and document how it behaves in the readme.",
     fixed_by="E-7", task_type_in={"review", "documentation"})

# ------------------------------------------------------------------ AE-08: security stems and words (E-8)
for _word in ("authn", "authz", "OAuth2", "reauthenticate", "mTLS", "TLS1.3", "api key", "2FA",
              "OTP", "SSO", "SAML", "bcrypt", "RBAC", "CORS", "sanitize", "encrypted", "cryptographic"):
    case("security-word-" + _word.lower().replace(" ", "-"),
         "Rework how the account service deals with %s for incoming calls." % _word,
         fixed_by="E-8", risk=(4, 5))
case("authority-is-not-auth", "Rename the authority field of the address model to host.",
     fixed_by="E-8", risk=(1, 3), premium=False)
case("cryptocurrency-is-not-crypt", "Show the cryptocurrency price in the header widget and format it with two decimals.",
     fixed_by="E-8", risk=(1, 3), premium=False)
case("cryptic-is-not-crypt", "Make the cryptic error message in the importer readable.",
     fixed_by="E-8", risk=(1, 3), premium=False)
case("hotfix-is-debugging", "Ship the hotfix for the date formatting in the export.",
     fixed_by="E-8", task_type_in={"debugging"})

# ------------------------------------------------------------------ AE-09: role by type only without a code verb (E-9)
case("research-then-implement",
     "Research the options for the cache layer, then implement the best one in src/cache/store.py.",
     fixed_by="E-9", roles_has={"implementer"})
case("plan-heading-with-changes",
     "# Plan\n\nAdd a getter to src/store/forms.ts and wire it into src/views/Editor.vue; add a test.",
     fixed_by="E-9", roles_has={"implementer"})
case("research-no-code-changes",
     "Research whether the legacy export can be removed. Findings only, no code changes.",
     fixed_by="E-9", roles_absent={"implementer"})
case("review-only-listing",
     "Review the diff of the retry change and list the problems you find.",
     fixed_by="E-9", roles_absent={"implementer"}, roles_has={"reviewer"})

# ------------------------------------------------------------------ AE-10: files that are not change targets (E-10)
case("trace-paths-are-not-files",
     "Fix the crash when the profile page opens.\n\nTraceback (most recent call last):\n"
     "  File \"/app/src/server/handler.py\", line 10, in run\n"
     "  File \"/app/src/server/routes.py\", line 20, in view\n"
     "  File \"/usr/lib/python3/site-packages/flask/app.py\", line 30, in dispatch\n"
     "  File \"/app/src/db/session.py\", line 70, in get\nKeyError: 'user'",
     fixed_by="E-10", scope=(1, 1))
case("system-paths-are-not-files",
     "The nightly job fails. It logs to /var/log/app/error.log and /var/log/app/cron.log, reads "
     "/etc/app/settings.yaml and /etc/app/db.ini, and starts /opt/app/run.sh. Fix the day of week in the schedule.",
     fixed_by="E-10", scope=(1, 1))
case("fenced-block-paths-are-not-files",
     "Fix the label colour in src/ui/label.css.\n\n```\nsrc/a/one.ts\nsrc/a/two.ts\nsrc/b/three.ts\nsrc/b/four.ts\n```\n",
     fixed_by="E-10", scope=(1, 1))
case("placeholder-paths-are-not-files",
     "Rename the helper in utils.ts. Examples of the new layout: src/a/one.ts, src/a/two.ts, src/b/three.ts, "
     "src/b/four.ts. Elsewhere src/.../mod.ts stays as it is.",
     fixed_by="E-10", scope=(1, 1))
case("framework-names-are-not-files",
     "Update the greeting text. The page runs on Node.js, Vue.js, Next.js, Chart.js and Express.js but the fix is one string.",
     fixed_by="E-10", scope=(1, 1))
case("check-command-is-not-a-file",
     brief("the label is aligned", ["src/ui/label.css"], "Align the label with the input",
           check="python3 tests/run_ui.py tests/ui/label_check.py"),
     fixed_by="E-10", scope=(1, 1))
case("same-file-three-roots",
     "Fix the null check in parser.py. In parser.py the function reads the input; see also ./parser.py and src/parser.py.",
     fixed_by="E-10", scope=(1, 1))
case("different-files-still-count",
     "Touch src/a/router.py, src/b/views.py and src/c/forms.py and src/d/models.py to pass the flag through.",
     scope=(2, 5))

# ------------------------------------------------------------------ AE-11: size words and acceptance threshold (E-11)
case("major-menu-label", "Change the label of the major menu from 'Big Sale' to 'Sale' in the header.",
     fixed_by="E-11", complexity=(1, 1))
case("large-button-colour", "The large upload button has the wrong colour, change it to blue.",
     fixed_by="E-11", complexity=(1, 1))
case("rewrite-one-sentence", "Rewrite one sentence in the intro of the welcome email.",
     fixed_by="E-11", complexity=(1, 1))
case("end-to-end-test-name", "Fix the typo in the end-to-end test name.",
     fixed_by="E-11", complexity=(1, 1))
case("all-the-tests-pass", "Fix the off-by-one in the pager so that all the tests pass.",
     fixed_by="E-11", scope=(1, 1))
case("five-short-clauses",
     brief("a is done; b is done; c is done; d is done; e is done", ["src/lists/paginate.py"],
           "Fix the off-by-one in the pagination helper"),
     fixed_by="E-11", complexity=(1, 1))
case("major-refactor-phrase", "This is a major refactor of the billing module: split it into three packages.",
     fixed_by="E-11", complexity=(2, 5))

# ------------------------------------------------------------------ AE-12: token and migration are not always risk (E-12)
case("llm-token-usage", "Estimate the LLM token usage per request and trim the prompt to fit the budget.",
     fixed_by="E-12", risk=(1, 3), premium=False)
case("design-tokens", "Replace the hard-coded spacing with the design tokens in the card styles.",
     fixed_by="E-12", risk=(1, 3), premium=False)
case("signing-token-still-risk", "Rotate the signing token of the webhook receiver and revoke the old one.",
     fixed_by="E-12", risk=(4, 5))
case("migration-research-only",
     "Research how a migration to the new queue library could work. Findings only, no code changes.",
     fixed_by="E-12", risk=(1, 2), premium=False)
case("migration-spike", "Spike: how long would the migration of the job runner to the new queue take? Report only.",
     fixed_by="E-12", risk=(1, 2), premium=False)

# ------------------------------------------------------------------ AE-13: token, login, sandbox need an auth context (E-13)
case("token-volume", "Report the token volume per request in the usage dashboard and chart the tokens per model.",
     fixed_by="E-13", risk=(1, 3), premium=False)
case("tokens-json", "Load the colour definitions from tokens.json instead of the hard-coded table in the theme.",
     fixed_by="E-13", risk=(1, 3), premium=False)
case("login-form-test", "Add a test for the login form that checks the empty-field message.",
     fixed_by="E-13", risk=(1, 3), premium=False)
case("test-sandbox", "Start the demo sandbox with seeded data so the sales team can click through it.",
     fixed_by="E-13", risk=(1, 3), premium=False)
case("session-token-exposed", "The session token is exposed in the URL after login: move it to a cookie.",
     fixed_by="E-13", risk=(4, 5))
case("login-lockout", "Lock the login after five wrong password attempts and say so in the message.",
     fixed_by="E-13", risk=(4, 5))
case("sandbox-escape", "Prevent a plugin from escaping the sandbox through the file API.",
     fixed_by="E-13", risk=(4, 5))
case("token-sentence-boundary", "Show the token count in the footer. The cookie banner has a typo.",
     fixed_by="E-13", risk=(1, 3), premium=False)

# ------------------------------------------------------------------ AE-14: `spec` is not a plan (E-14)
case("spec-file-name", "Fix the off-by-one in the pager; pager.spec.ts shows the failing case.",
     fixed_by="E-14", task_type_not={"planning"}, roles_has={"implementer"})
case("spec-file-word", "Update the spec file of the pager component so it matches the new label.",
     fixed_by="E-14", task_type_not={"planning"}, roles_has={"implementer"})
case("test-file-name-no-type", "Rename the helper used in widget.test.js and in the form.",
     fixed_by="E-14", task_type_not={"testing", "planning"})

# ------------------------------------------------------------------ AE-15: an implementation verb gives an implementer (E-15)
case("research-and-implement",
     "Investigate why the importer is slow, compare two parsing libraries and implement the faster one.",
     fixed_by="E-15", roles_has={"implementer"})
case("architecture-and-implement",
     "Define the architecture of the plugin loader and build the first version of it in the core package.",
     fixed_by="E-15", roles_has={"implementer"})
case("research-findings-only", "Investigate why the importer is slow and compare two parsing libraries. Findings only.",
     fixed_by="E-15", roles_absent={"implementer"})
case("architect-whole-word", "Describe the architectural layers of the billing module in the docs.",
     fixed_by="E-15", task_type_in={"architecture"})

# ------------------------------------------------------------------ AE-16: `mixed` from the head of the brief only (E-16)
case("mixed-words-in-acceptance",
     brief("a test covers it; the review notes are in the pr; the readme documents the flag; the old bug is fixed",
           ["src/lists/paginate.py"], "Rename the page size constant in the pagination helper",
           "The constant is called PAGE_SZ and should be PAGE_SIZE.\n\n## Out of scope\n\nReview of the other helpers, "
           "documentation of the module, research into other pagers, and a plan for a bigger rewrite."),
     fixed_by="E-16", task_type_not={"mixed"})
case("mixed-words-in-head",
     "Investigate the crash, fix it, review the patch and document the result in the readme.",
     fixed_by="E-16", task_type_in={"mixed"})

# ------------------------------------------------------------------ AE-17: what is not a file to change (E-17)
case("own-task-file-and-readme",
     brief("the label is aligned", ["docs/tasks/proposed/align-label.md", "README.md", "CLAUDE.md", "src/ui/label.css"],
           "Align the label with the input"),
     fixed_by="E-17", scope=(1, 1))
case("library-js-names", "Fix the glow in the preview. It draws with fabric.js, konva.js and pixi.js but the fix is one number.",
     fixed_by="E-17", scope=(1, 1))
case("same-basename-two-prefixes",
     "Fix the null check in src/form/parser.ts and components/form/src/form/parser.ts and form/parser.ts.",
     fixed_by="E-17", scope=(1, 1))
case("generic-basename-still-two",
     "Add the flag to src/a/index.ts, src/b/index.ts and src/c/index.ts and src/d/index.ts.",
     scope=(2, 5))

# ------------------------------------------------------------------ P8-6: stage difficulty (one classification)
case("difficulty-light-small-fix", brief("the last page of the list is not empty any more",
                                         ["src/lists/paginate.py"], "Fix the off-by-one in the pagination helper"),
     fixed_by="P8-6", difficulty_all="light")
case("difficulty-heavy-security", "Rotate the API token and move the password out of the config file into the secret store.",
     fixed_by="P8-6", difficulty_all="heavy")
case("difficulty-heavy-many-files", "Fix the label alignment in the preview.",
     fixed_by="P8-6", context={"affected_files": 12}, difficulty_all="heavy")
case("difficulty-normal-four-files", "Fix the label alignment in the preview.",
     fixed_by="P8-6", context={"affected_files": 4}, difficulty_all="normal")

# ------------------------------------------------------------------ UK translations (same strategy as EN)
UK_FIX = brief("остання сторінка "
               "списку більше не "
               "порожня", ["src/lists/paginate.py"],
               "Виправити помилку "
               "на одиницю в пагінації",
               "Остання сторінка "
               "повторює останній "
               "елемент.")
UK_FEATURE = brief("сторінка профілю "
                   "показує аватар; "
                   "завантаження "
                   "перевіряє розмір; "
                   "старий аватар "
                   "видаляється; "
                   "форма показує "
                   "помилки; маршрут "
                   "у /profile; тести покривають "
                   "усе це.", SEVEN,
                   "Додати аватар "
                   "на сторінку профілю",
                   "Користувач завантажує "
                   "аватар.")
UK_PATHS = ("Перенести завантажувач "
            "налаштувань з lib/old/settings.py у "
            "lib/core/settings.py і оновити імпорт "
            "у lib/core/__init__.py, lib/cli/main.py, lib/web/app.py, tests/test_settings.py.")
UK_DOC = brief("розділ встановлення "
               "відповідає поточній "
               "команді", ["README.md"],
               "Оновити розділ "
               "встановлення у README")
UK_ALIGN = brief("мітку вирівняно",
                 ["src/ui/label.css"],
                 "Вирівняти мітку "
                 "з полем вводу")
UK_AUTHOR = brief("посібник автора "
                  "плагіна перелічує "
                  "порядок hooks", ["docs/plugins.md"],
                  "Описати порядок hooks "
                  "для plugin author")
UK_SMALL_ONE = ("Виправити опечатку "
                "в docs/overview.md")

case("uk-small-fix", UK_FIX, pair_of="small-fix", signals_has={"non_english_text"})
case("uk-feature-seven-files", UK_FEATURE, pair_of="big-feature-seven-files-six-items",
     fixed_by="E-6", signals_has={"non_english_text"}, strategy_not={"direct"})
case("uk-six-paths", UK_PATHS, pair_of="six-paths-in-prose", fixed_by="E-1", scope=(3, 5))
case("uk-doc-update", UK_DOC, pair_of="doc-update", signals_has={"non_english_text"})
case("uk-small-fix-unchanged", UK_ALIGN, pair_of="small-fix-unchanged-by-size", stages=(1, 1))
case("uk-plugin-author", UK_AUTHOR, pair_of="plugin-author", fixed_by="E-3", risk=(1, 3), premium=False)
case("uk-one-path-small", UK_SMALL_ONE, pair_of="one-path-small", scope=(1, 1), stages=(1, 1))
case("mixed-language-one-path-small", "Fix це typo у docs/overview.md please", pair_of="one-path-small", scope=(1, 1), stages=(1, 1))

# ------------------------------------------------------------------ the runner
ROLES = {"researcher", "planner", "implementer", "reviewer", "architect", "analyst", "tester", "documenter"}


def analyse(c):
    payload = {"task": c["task"], "mode": "heuristic"}
    if c["expect"].get("context") is not None:
        payload["context"] = c["expect"]["context"]
    return ta.analyze(payload)


def problems(c, d):
    e, a = c["expect"], d["analysis"]
    rec = d["recommendation"]
    roles = {s["role"] for s in rec["stages"]}
    out = []
    for key in ("scope", "risk", "complexity"):
        if key in e and not e[key][0] <= a[key] <= e[key][1]:
            out.append("%s %s not in %s" % (key, a[key], e[key]))
    if "stages" in e and not e["stages"][0] <= len(rec["stages"]) <= e["stages"][1]:
        out.append("stages %d not in %s" % (len(rec["stages"]), e["stages"]))
    if "strategy_in" in e and rec["strategy"] not in e["strategy_in"]:
        out.append("strategy %s not in %s" % (rec["strategy"], sorted(e["strategy_in"])))
    if "strategy_not" in e and rec["strategy"] in e["strategy_not"]:
        out.append("strategy %s is forbidden" % rec["strategy"])
    if "task_type_in" in e and a["task_type"] not in e["task_type_in"]:
        out.append("task_type %s not in %s" % (a["task_type"], sorted(e["task_type_in"])))
    if "task_type_not" in e and a["task_type"] in e["task_type_not"]:
        out.append("task_type %s is forbidden" % a["task_type"])
    if "roles_absent" in e and roles & e["roles_absent"]:
        out.append("roles %s include %s" % (sorted(roles), sorted(roles & e["roles_absent"])))
    if "roles_has" in e and not e["roles_has"] <= roles:
        out.append("roles %s lack %s" % (sorted(roles), sorted(e["roles_has"] - roles)))
    if "signals_has" in e and not e["signals_has"] <= set(d["signals"]):
        out.append("signals lack %s" % sorted(e["signals_has"] - set(d["signals"])))
    if "signals_absent" in e and e["signals_absent"] & set(d["signals"]):
        out.append("signals include %s" % sorted(e["signals_absent"] & set(d["signals"])))
    if "premium" in e:
        premium = any(s["model_tier"] != "free" for s in rec["stages"])
        if premium != e["premium"]:
            out.append("premium_preferred %s, expected %s" % (premium, e["premium"]))
    if "difficulty_all" in e:
        got = {s.get("difficulty") for s in rec["stages"]}
        if got != {e["difficulty_all"]}:
            out.append("difficulty %s, expected all %s" % (sorted(str(x) for x in got), e["difficulty_all"]))
    if not roles <= ROLES:
        out.append("unknown roles %s" % sorted(roles - ROLES))
    return out


SEEDS = (0, 1, 2, 3)            # PYTHONHASHSEED values of the determinism check (E-7)


def digest():
    """Every case's reading as one canonical JSON text: what the determinism check compares."""
    out = {}
    for c in CASES:
        d = analyse(c)
        out[c["id"]] = {"analysis": d["analysis"], "recommendation": d["recommendation"],
                        "signals": d["signals"]}
    return json.dumps(out, sort_keys=True, ensure_ascii=False)


def seed_problems():
    """E-7: the same briefs analysed in fresh processes under different hash seeds must give
    byte-identical JSON. Returns a list of problems, empty when every seed agrees."""
    texts = {}
    for seed in SEEDS:
        env = dict(os.environ, PYTHONHASHSEED=str(seed))
        done = subprocess.run([sys.executable, os.path.abspath(__file__), "--digest"], env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        if done.returncode != 0:
            return ["seed %d: the digest run failed: %s" % (seed, done.stderr.strip()[-300:])]
        texts[seed] = done.stdout
    first = texts[SEEDS[0]]
    bad = ["seed %d differs from seed %d" % (seed, SEEDS[0]) for seed in SEEDS[1:] if texts[seed] != first]
    print("seed check: PYTHONHASHSEED %s -> %s" % (
        ",".join(str(x) for x in SEEDS), "identical output" if not bad else "; ".join(bad)))
    return bad


def main():
    started = time.time()
    by_id = {}
    failed, expected_fail, unexpected_pass, passed = [], [], [], 0
    for c in CASES:
        d = analyse(c)
        by_id[c["id"]] = d
        bad = problems(c, d)
        if c["pair_of"] and c["pair_of"] in by_id:
            en = by_id[c["pair_of"]]
            if d["recommendation"]["strategy"] != en["recommendation"]["strategy"]:
                bad.append("strategy %s differs from the EN twin %s (%s)" % (
                    d["recommendation"]["strategy"], c["pair_of"], en["recommendation"]["strategy"]))
        pending = c["fixed_by"] is not None and c["fixed_by"] not in LANDED
        if bad and pending:
            expected_fail.append(c["id"])
            print("  xfail %-38s [%s] %s" % (c["id"], c["fixed_by"], "; ".join(bad)))
        elif bad:
            failed.append(c["id"])
            print("  FAIL  %-38s %s" % (c["id"], "; ".join(bad)))
        else:
            passed += 1
            if pending:
                unexpected_pass.append(c["id"])
                print("  xpass %-38s [%s] passes before its step landed" % (c["id"], c["fixed_by"]))
            else:
                print("  ok    %s" % c["id"])
    seconds = time.time() - started
    print("\n%d cases: %d pass, %d expected-fail (step not landed), %d FAIL, %.2fs" % (
        len(CASES), passed, len(expected_fail), len(failed), seconds))
    if seconds >= 5:
        failed.append("benchmark slower than 5s")
    failed.extend(seed_problems())
    return 1 if failed else 0


if __name__ == "__main__":
    if "--digest" in sys.argv:
        print(digest())
        sys.exit(0)
    sys.exit(main())
