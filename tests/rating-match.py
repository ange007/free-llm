# -*- coding: utf-8 -*-
"""`litellm/rating_match.py`: which published rating a catalogue id answers to - the spellings it must meet and the models it must never merge.

Plain assertions, no pytest, no network, no files outside a temporary directory: `python3 tests/rating-match.py`. The index and the alias file are
built here (made-up model names), in the shape `quality-index-build` writes them: a key is the name with letters, digits and dots, and the alias file
lists every name a key is known by.

  1. spellings that are the SAME weights meet their key: a serving tail (`-instruct-fp8-fast`, `-batch`), an `instruct` inside the name, a key
     that carries only the precision tag or the flagship size, the words in another order
  2. a mode or tier the sources do not rate by itself is a FAMILY match (discounted); one they do rate is exact
  3. a moving alias with no version is read as the line's newest release, and as nothing when the line has none to name
  4. models that look alike are never merged: `x-8b` / `x-70b`, `x-2.5` / `x-25`, `flash` / `flash-lite`, a size beside an unsized name
  5. an index entry that rates nothing is never a match
  6. `quality-index-build` gives a BenchLM row with no score of its own an overall from its raw benchmarks, and only from two categories
  7. the planner's backfill (scoring.near_index_key) reads one BenchLM row kept under two spellings as one row, and still refuses two different rows
  8. a basket carried over from the last catalogue is rated again
  9. the index carries the names each key answers to, and they are no score
"""
import atexit
import importlib.machinery
import importlib.util
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "litellm")]
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")

import rating_match                                                       # noqa: E402

failed = []


def check(claim, ok, detail=""):
    if ok:
        print("  ok    %s" % claim)
    else:
        failed.append(claim)
        print("  FAIL  %s%s" % (claim, "  -> " + str(detail) if detail else ""))


def row(overall, **more):
    return dict({"overall": overall, "source": "benchlm", "evidence": "supported"}, **more)


# key, the names it is known by, the entry
ROWS = [
    ("zeta-9-70b", ["Zeta 9 70B", "zeta-9-70b"], row(60.0)),
    ("zeta7bv0.3", ["Zeta 7B v0.3", "zeta-7b-v0-3"], row(50.0)),
    ("orbit8x22binstructv0.1", ["Orbit 8x22B Instruct v0.1", "orbit-8x22b-instruct-v0-1"], row(55.0)),
    ("orb4o", ["Orb 4o", "orb-4o"], row(70.0)),
    ("quark3.5lightning30ba3bnvfp4", ["Quark 3.5 Lightning 30B A3B NVFP4", "quark-3-5-lightning-30b-a3b-nvfp4"], row(43.0)),
    ("quark3.5super120ba12b", ["Quark 3.5 Super 120B A12B", "quark-3-5-super-120b-a12b"], row(59.0)),
    ("quark3.5super120ba12bnvfp4", ["Quark 3.5 Super 120B A12B NVFP4", "quark-3-5-super-120b-a12b-nvfp4"], row(58.0)),
    ("quark3.5bolt74b", ["Quark 3.5 Bolt 74B", "quark-3-5-bolt-74b"], row(52.0)),
    ("quark4", ["Quark 4 8B", "quark-4-8b"], row(40.0)),
    ("quark4120b", ["Quark 4 120B", "quark-4-120b"], row(66.0)),
    ("drift3nano30ba3b", ["Drift 3 Nano 30B A3B", "drift-3-nano-30b-a3b"], row(51.0)),
    ("brisk1.5flash", ["Brisk 1.5 Flash", "brisk-1-5-flash"], row(40.0, released="2025-01-01")),
    ("brisk2.5flash", ["Brisk 2.5 Flash", "brisk-2-5-flash"], row(62.0, released="2026-05-01")),
    ("brisk2.5flashlite", ["Brisk 2.5 Flash-Lite", "brisk-2-5-flash-lite"], row(48.0, released="2026-06-01")),
    ("zetapro", ["Zeta Pro", "zeta-pro"], row(30.0, released="2023-12-01")),
    ("ember2", ["Ember 2", "ember-2"], row(60.0)),
    ("ember2fast", ["Ember 2 Fast", "ember-2-fast"], row(45.0)),
    ("ember3", ["Ember 3", "ember-3"], row(65.0)),
    ("gamma25", ["Gamma 25", "gamma-25"], row(40.0)),
    ("delta2.5", ["Delta 2.5", "delta-2-5"], row(41.0)),
    ("orbit4", ["Orbit 4"], {"evalplus": 79.3, "source": "evalplus", "stale": True}),         # a raw pass rate: rates nothing
    ("sigma2.0", ["Sigma 2.0", "sigma-2-0"], row(56.0)),
    ("mistralish", ["Mistralish"], row(24.8, source="lmarena")),                                    # an old model of a line whose newer release has a version and a size
    ("mistralish3.5128b", ["Mistralish 3.5 128B", "mistralish-3-5-128b"], row(58.6)),
    ("mark2.61t", ["mark2.61t"], {"overall": 42.6, "source": "manual"}),                           # a hand-typed row: its only name is the key, its dashes and dots lost
    ("pike4", ["Pike 4"], row(60.0)),
    ("pike4fast", ["Pike 4 Fast"], row(48.0)),
    ("pike4.1", ["Pike 4.1"], row(65.0)),
    ("quill2", ["Quill 2"], row(60.0)),
    ("quill2thinking", ["Quill 2 Thinking"], row(50.0)),
    ("wrenish3.1671b", ["wrenish3.1671b"], {"overall": 50.0, "source": "manual"}),                       # hand-typed: Wrenish 3.1 671B, its dots lost
    ("finch5.2fp8", ["finch5.2fp8"], {"overall": 44.0, "source": "manual"}),
    ("owlinstruct2", ["Owl Instruct 2"], row(30.0)),                                                  # listed BEFORE `owl2`: its `instruct`-less spelling is `owl-2`
    ("owl2", ["Owl 2"], row(60.0)),
    ("glint2.7b", ["Glint 2 7B", "glint-2-7b"], row(40.0, released="2026-01-01")),
    ("glint3.70b", ["Glint 3 70B", "glint-3-70b"], row(70.0, released="2026-06-01")),
    ("pebble1", ["Pebble 1", "pebble-1"], row(45.0, released="2026-02-01")),
    ("pebble18b", ["Pebble 1 8B", "pebble-1-8b"], row(35.0, released="2026-02-01")),
    ("ripple1", ["Ripple 1"], row(40.0, released="2026-01-01")),
    ("ripple270b", ["Ripple 2 70B", "ripple-2-70b"], row(70.0, released="2026-06-01")),
    ("kestrel25.08", ["Kestrel 25.08"], row(55.0)),
    ("pareto26.10", ["Pareto 26.10", "pareto-26-10"], row(70.0)),
    ("tern3.10", ["Tern 3.10"], row(52.0)),
]
INDEX = {key: entry for key, _names, entry in ROWS}
ALIASES = {"names": {key: names for key, names, _entry in ROWS}, "openrouter": []}
M = rating_match.Matcher(INDEX, ALIASES)


def key_of(model_id):
    hit = M.match(model_id)
    return hit[0] if hit else None


def kind_of(model_id):
    hit = M.match(model_id)
    return hit[2] if hit else None


def by_of(model_id):
    hit = M.match(model_id)
    return hit[3] if hit else ""


print("-- 1. the same weights, spelled with other serving words")
check("`instruct` inside the id: `lab/zeta-7b-instruct-v0.3` is `zeta-7b-v0.3`", (key_of("lab/zeta-7b-instruct-v0.3"), kind_of("lab/zeta-7b-instruct-v0.3")) == ("zeta7bv0.3", "exact"), by_of("lab/zeta-7b-instruct-v0.3"))
check("`instruct` inside the INDEX name: `orbit-8x22b-v0.1` meets `Orbit 8x22B Instruct v0.1`", key_of("orbit-8x22b-v0.1") == "orbit8x22binstructv0.1", by_of("orbit-8x22b-v0.1"))
check("a precision-plus-speed tail: `@x/zeta-9-70b-instruct-fp8-fast`", (key_of("@x/zeta-9-70b-instruct-fp8-fast"), kind_of("@x/zeta-9-70b-instruct-fp8-fast")) == ("zeta-9-70b", "exact"), by_of("@x/zeta-9-70b-instruct-fp8-fast"))
check("an instruct-plus-tier tail: `org/Zeta-9-70B-Instruct-Turbo`", key_of("org/Zeta-9-70B-Instruct-Turbo") == "zeta-9-70b", by_of("org/Zeta-9-70B-Instruct-Turbo"))
check("`-batch` on a SHORT key (`orb-4o`, five letters and digits)", (key_of("vendor/orb-4o-batch"), kind_of("vendor/orb-4o-batch")) == ("orb4o", "exact"), by_of("vendor/orb-4o-batch"))
check("`:free` and `-free` do not change the weights", key_of("vendor/orb-4o:free") == key_of("orb-4o-free") == "orb4o")
check("a key that exists only as the NVFP4 copy: the plain id meets it, as exact", (key_of("quark-3.5-lightning-30b-a3b"), kind_of("quark-3.5-lightning-30b-a3b")) == ("quark3.5lightning30ba3bnvfp4", "exact"), by_of("quark-3.5-lightning-30b-a3b"))
check("a key with the flagship size and the id without it: the base key, not the NVFP4 copy", key_of("quark-3.5-super:free") == "quark3.5super120ba12b", by_of("quark-3.5-super:free"))
check("the same words in another order: `drift-nano-3-30b-a3b` is `drift-3-nano-30b-a3b`", (key_of("vendor/drift-nano-3-30b-a3b"), kind_of("vendor/drift-nano-3-30b-a3b")) == ("drift3nano30ba3b", "exact"), by_of("vendor/drift-nano-3-30b-a3b"))
check("a version written with dots or with dashes is one version", key_of("quark-3.5-bolt-74b") == key_of("quark-3-5-bolt-74b:free") == key_of("quark-3-5-bolt-74b-fp8") == "quark3.5bolt74b")
check("`matched_by` of the new exact forms reads `<how>=<key>` or `<how>:<form>=<key>` (the panel parses at `=`)",
      all("=" in by_of(m) and by_of(m).split("=", 1)[1] == key_of(m) for m in ("lab/zeta-7b-instruct-v0.3", "vendor/orb-4o-batch", "quark-3.5-super", "vendor/drift-nano-3-30b-a3b")))

print("-- 2. a mode or tier: family, never exact, unless a source rates the mode itself")
hit = M.match("zeta-9-70b-thinking")
check("`zeta-9-70b-thinking` is a family match of `zeta-9-70b`", bool(hit) and hit[0] == "zeta-9-70b" and hit[2] == "family", hit)
item = {"id": "zeta-9-70b-thinking"}
rating_match.rate(item, M)
check("... and the row is discounted by the family weight (60.0 x 0.85)", item.get("quality") == 51.0 and item.get("matched_as") == "family" and item.get("quality_published") == 60.0, item)
check("`ember-2-fast` that a source rates itself is exact, with its own number", (key_of("ember-2-fast"), kind_of("ember-2-fast")) == ("ember2fast", "exact"))
check("`ember-3-fast` meets nothing where only `ember-3` is rated (`fast` often names a smaller distilled model, it is no mode), `ember-3-thinking` is the family of `ember-3`", (key_of("ember-3-fast"), key_of("ember-3-thinking"), kind_of("ember-3-thinking")) == (None, "ember3", "family"), by_of("ember-3-thinking"))
check("a mode on a lite model stays on the lite model: `brisk-2.5-flash-lite-thinking` is `flash-lite`", key_of("brisk-2.5-flash-lite-thinking") == "brisk2.5flashlite")
check("a mode word with nothing before it is no mode", key_of("thinking") is None and key_of("fast") is None)
check("modes are cut one at a time from the right and the nearest rated name wins: `pike-4-fast-reasoning` is `pike-4-fast`, not `pike-4`",
      (key_of("pike-4-fast-reasoning"), kind_of("pike-4-fast-reasoning")) == ("pike4fast", "family"), by_of("pike-4-fast-reasoning"))
check("... `quill-2-thinking-reasoning` is `quill-2-thinking` (rated), `pike-4-thinking-reasoning` is `pike-4` (nothing nearer)",
      (key_of("quill-2-thinking-reasoning"), key_of("pike-4-thinking-reasoning")) == ("quill2thinking", "pike4"))
check("... and `fast` is no mode: `pike-4-1-fast-reasoning` meets nothing where only `pike-4.1` is rated (it was taken for `pike-4.1` at 0.85)",
      key_of("pike-4-1-fast-reasoning") is None and key_of("pike-4.1-fast") is None, by_of("pike-4-1-fast-reasoning"))
NO_TIERS = rating_match.Matcher(INDEX, ALIASES, tiers=False)
check("a rating SOURCE's own names are not read as tiers (`tiers=False`, what quality-index-build joins sources with): `ember-3-thinking`, `zeta-9-70b-thinking` and `brisk-flash-latest` meet nothing,"
      " the same spellings and exact names still do",
      NO_TIERS.match("ember-3-thinking") is None and NO_TIERS.match("zeta-9-70b-thinking") is None and NO_TIERS.match("brisk-flash-latest") is None
      and NO_TIERS.match("ember-2-fast")[0] == "ember2fast" and NO_TIERS.match("vendor/orb-4o-batch")[0] == "orb4o")

print("-- 3. a moving alias without a version")
hit = M.match("brisk-flash-latest")
check("`brisk-flash-latest` is the newest release of the line, as family, and says it is a moving alias",
      bool(hit) and hit[0] == "brisk2.5flash" and hit[2] == "family" and hit[3].endswith("(moving alias)"), hit)
check("... not the lite model, and not an older release", key_of("~vendor/brisk-flash-latest") == "brisk2.5flash")
check("a line whose only key has no version is no answer: `zeta-pro-latest`", key_of("zeta-pro-latest") is None and key_of("~lab/zeta-pro-latest") is None)
check("a line no key names is no answer", key_of("unknown-line-latest") is None)
check("an alias with no size is not the newest SIZED release: `glint-latest` (7B in 2026-01, 70B in 2026-06) and `ripple-latest` (unsized 1, sized 2 later) meet nothing",
      key_of("glint-latest") is None and key_of("ripple-latest") is None, (by_of("glint-latest"), by_of("ripple-latest")))
check("... an unsized key of the newest release is read: `pebble-latest` is `pebble-1`, not `pebble-1-8b`", key_of("pebble-latest") == "pebble1", by_of("pebble-latest"))
check("an alias that carries a version keeps the old rule: exact becomes family", (kind_of("brisk-2.5-flash-latest"), key_of("brisk-2.5-flash-latest")) == ("family", "brisk2.5flash"))

print("-- 4. models that look alike are not merged")
check("`x-8b` is not `x-70b`: `zeta-9-8b` meets nothing", key_of("zeta-9-8b") is None, by_of("zeta-9-8b"))
check("`x-80b` is not `x-70b`", key_of("zeta-9-80b") is None)
check("an unsized `zeta-9` does not take the sized `zeta-9-70b` (its five letters are too few to prove a flagship)", key_of("zeta-9") is None)
check("an unsized id beside a small AND a large sized key is ambiguous: `quark-4` meets nothing", key_of("quark-4") is None, by_of("quark-4"))
check("the sized ids meet their own key: `quark-4-8b` and `quark-4-120b`", (key_of("quark-4-8b"), key_of("quark-4-120b")) == ("quark4", "quark4120b"))
check("`x-2.5` is not `x-25`: `gamma-2.5` meets nothing and `gamma-25` meets `gamma-25`", (key_of("gamma-2.5"), key_of("gamma-25")) == (None, "gamma25"), by_of("gamma-2.5"))
check("... the other way: `delta-25` meets nothing, `delta-2.5` and `delta-2-5` meet `delta-2.5`", (key_of("delta-25"), key_of("delta-2.5"), key_of("delta-2-5")) == (None, "delta2.5", "delta2.5"))
check("... also behind a precision tail: `gamma-2.5-bf16` is not `gamma-25`", key_of("gamma-2.5-bf16") is None, by_of("gamma-2.5-bf16"))
check("`flash` is not `flash-lite`: `brisk-2.5-flash` and `brisk-2.5-flash-lite` meet their own keys", (key_of("brisk-2.5-flash"), key_of("brisk-2.5-flash-lite")) == ("brisk2.5flash", "brisk2.5flashlite"))
check("a missing `.0` is not proof: `sigma-2` meets nothing where only `sigma-2.0` is rated, and `sigma-2.0` meets it", (key_of("sigma-2"), key_of("sigma-2.0")) == (None, "sigma2.0"))
check("a thinking mode is no licence to drop a size: `zeta-9-8b-thinking` meets nothing", key_of("zeta-9-8b-thinking") is None)
check("an unsized id is not the sized model of a later version: `mistralish` is `Mistralish`, not `Mistralish 3.5 128B` (the version and the size are not one `35128b`)",
      (key_of("mistralish"), key_of("lab/mistralish:free")) == ("mistralish", "mistralish"), by_of("mistralish"))
check("... while the id of that version without its size is the sized key: `mistralish-3.5`", key_of("mistralish-3.5") == "mistralish3.5128b", by_of("mistralish-3.5"))
check("a hand-typed row is met by its flat spelling: `lab/mark-2.6-1t` is `mark2.61t`", key_of("lab/mark-2.6-1t") == "mark2.61t", by_of("lab/mark-2.6-1t"))

check("a hand-typed key has lost its dots: `wrenish-3` is not `wrenish3.1671b` (671b read as a size), but a precision tag still extends it: `finch-5.2` is `finch5.2fp8`",
      (key_of("wrenish-3"), key_of("wrenish-3.1")) == (None, None) and key_of("finch-5.2") == "finch5.2fp8", (by_of("wrenish-3"), by_of("finch-5.2")))
check("a key's own name is never shadowed by another key's derived spelling, whatever the order: `owl-2` is `Owl 2`, listed after `Owl Instruct 2`",
      key_of("owl-2") == "owl2" and key_of("owl-instruct-2") == "owlinstruct2", (by_of("owl-2"), by_of("owl-instruct-2")))
check("a release month is one name in both spellings: `kestrel-2508`, `kestrel-25-08` and `kestrel-25.08` are `Kestrel 25.08`",
      key_of("kestrel-2508") == key_of("kestrel-25-08") == key_of("kestrel-25.08") == "kestrel25.08", by_of("kestrel-2508"))
check("... but real versions keep their dot: `pareto-26.1`, `pareto-261`, `pareto-26.9` are not `pareto-26.10`, `tern-310` and `tern-3.1` are not `tern-3.10`, `kestrel-25.13` / `kestrel-2513` are not it either",
      [key_of(i) for i in ("pareto-26.1", "pareto-261", "pareto-26.9", "tern-310", "tern-3.1", "kestrel-25.13", "kestrel-2513")] == [None] * 7
      and key_of("tern-3.10") == "tern3.10" and key_of("pareto-26.10") == "pareto26.10")
check("... and a size next to such a pair is no date: `x-30-12b` keeps its dot (`shape`)", rating_match.shape("x-30-12b") != rating_match.shape("x-3012b")
      and rating_match.shape("x-25.08") == rating_match.shape("x-2508") and rating_match.shape("x-2.5") != rating_match.shape("x-25"))

print("-- 5. an entry that rates nothing is not a match")
check("the raw-pass-rate row is out of the matcher's index", "orbit4" not in M.index and "zeta-9-70b" in M.index)
check("`orbit-4-0125-preview` is not given the score-less `orbit-4` (a family match to it would end the search with nothing)", key_of("orbit-4-0125-preview") is None and key_of("orbit-4") is None)
check("`usable` says what rates something", rating_match.usable(row(1.0)) and rating_match.usable(5) and rating_match.usable({"coding": 3.0})
      and not rating_match.usable({"evalplus": 70.0}) and not rating_match.usable({"overall": None}) and not rating_match.usable(True))

print("-- 6. quality-index-build: a row BenchLM scores nowhere")
scratch = tempfile.mkdtemp(prefix="rating-match-")
atexit.register(shutil.rmtree, scratch, ignore_errors=True)
os.environ.update({"QI_OUT": os.path.join(scratch, "quality-index.json"), "QI_RATINGS": scratch, "QI_CATALOG": os.path.join(scratch, "model-catalog.json")})
loader = importlib.machinery.SourceFileLoader("quality_index_build_t", os.path.join(ROOT, "litellm", "quality-index-build"))
spec = importlib.util.spec_from_loader("quality_index_build_t", loader)
qib = importlib.util.module_from_spec(spec)
loader.exec_module(qib)


def bench_row(slug, coding=None, agentic=None, swe=None, tb=None):
    cats = {"coding": coding, "agentic": agentic}
    return {"slug": slug, "canonicalModelKey": slug, "model": slug.upper(), "releaseDate": "2026-07-01", "family": {"familyKey": slug},
            "scores": {"displayScore": 50.0 if coding is not None else 0, "displayCategoryScores": cats},
            "benchmarks": {"coding": {"sweVerified": swe} if swe is not None else {}, "agentic": {"terminalBench2": tb} if tb is not None else {}}}


rows = [bench_row("s%d" % i, coding=0.5 * x + 10, agentic=float(y), swe=x, tb=y) for i, (x, y) in enumerate([(40, 10), (50, 20), (60, 30), (70, 40), (80, 50), (90, 60)])]
two, one, none, taken = bench_row("two-cats", swe=60, tb=40), bench_row("one-cat", swe=60), bench_row("no-bench"), bench_row("taken", swe=60, tb=40)
built = qib.from_benchlm({"items": rows + [two, one, none, taken], "sourceLastUpdated": "2026-10-20"}, {})
names = {}
pending = {}
qib.impute_categories(rows + [two, one, none, taken], built, pending)
check("`impute_categories` makes no row itself: a row nobody scored waits for the other sources (it was written first and took the key AA then merged into)",
      "twocats" not in built and len(pending) == 3, sorted(built)[:8])
built["taken"] = {"overall": 51.6, "source": "artificial-analysis"}          # a measurement another source made for that name
added = qib.add_unscored(pending, built, names, "2026-10-20")
fresh = built.get("twocats")
check("a row with two categories fitted from raw benchmarks becomes a row: coding 40, agentic 40, overall 0.85 x 40 = 34",
      bool(fresh) and fresh.get("coding") == 40.0 and fresh.get("agentic") == 40.0 and fresh.get("overall") == 34.0 and fresh.get("overall_raw") == 40.0, fresh)
check("... marked imputed in both, with its release and family, and known by its names",
      bool(fresh) and fresh.get("imputed") == ["agentic", "coding", "overall"] and fresh.get("source") == "benchlm" and fresh.get("released") == "2026-07-01"
      and "TWO-CATS" in names.get("twocats", []), (fresh, names))
check("a row with ONE category fitted stays unrated (one raw benchmark is not a rating), and so does one with none", "onecat" not in built and "nobench" not in built and added == 1, added)
check("a name another source already rated keeps that source's row: a fit from raw benchmarks never outranks a measurement", built["taken"] == {"overall": 51.6, "source": "artificial-analysis"}, built["taken"])
check("the scored rows are untouched", built["s0"].get("coding") == 30.0 and "imputed" not in built["s0"], built["s0"])
item = {"id": "vendor/two-cats"}
kind = rating_match.rate(item, rating_match.Matcher(built, {"names": names, "openrouter": []}))
check("`rate` puts the new row on a catalogue item: overall 34.0 and the coding it was fitted to",
      kind == "exact" and item.get("quality") == 34.0 and item["categories"].get("coding") == 40.0, item)

print("-- 7. the planner's backfill: one BenchLM row under two spellings is one row")
os.environ.setdefault("PROVIDER_REGISTRY", os.path.join(ROOT, "litellm", "providers-registry.json"))
from modelplan import scoring                                             # noqa: E402

same = row(43.0, family_key="nemo-lightning")
spread = {"nemo3.5lightning30ba3bnvfp4": same, "nemo35lightning30ba3bnvfp4": same, "metanemo35lightning30ba3bnvfp4": {"overall": 39.9, "source": "lmarena"}}
key, status = scoring.near_index_key("vendor/nemo-3.5-lightning-30b-a3b", spread)
check("two BenchLM keys of ONE row and an LMArena key: the BenchLM row, exact (it was `ambiguous` and left unrated)", status == "exact" and key in ("nemo3.5lightning30ba3bnvfp4", "nemo35lightning30ba3bnvfp4"), (key, status))
other = dict(spread, nemo35lightning30ba3bnvfp4=row(47.0, family_key="nemo-lightning-b"))
key, status = scoring.near_index_key("vendor/nemo-3.5-lightning-30b-a3b", other)
check("two BenchLM keys with DIFFERENT numbers are still ambiguous: nothing is guessed", status == "ambiguous", (key, status))

print("-- 8. a basket carried over from the last catalogue is rated again")
rows8 = [
    {"id": "vendor/zeta-9-70b", "quality": 40.0, "categories": {"coding": 30.0}, "matched_as": "exact", "matched_by": "id=zeta-9-70b", "rating_source": "benchlm", "bench": 3, "latency": 900},
    {"id": "vendor/orb-4o-batch", "quality": None, "categories": {}},
    {"id": "vendor/gone-model-1", "quality": 33.0, "categories": {"coding": 20.0}, "matched_as": "exact", "matched_by": "id=gone", "rating_source": "benchlm", "bench": 2},
    {"id": "vendor/never-heard-of-it", "quality": 55.0, "categories": {}, "quality_inherited_from": "other-basket"},
    {"id": "vendor/delta-2.5", "quality": 12.0, "categories": {}, "quality_inherited_from": "other-basket"},
    {"id": "vendor/not-a-model", "quality": None, "categories": {}},
]
counts = rating_match.rerate(rows8, M)
check("rows rated again: one new, two moved by a point or more (the stale figure and the inherited one a row of its own replaces), one lost", counts == (1, 2, 1), counts)
check("a row the index rates differently takes today's figure, and keeps what it measured itself",
      rows8[0]["quality"] == 60.0 and rows8[0]["bench"] == 3 and rows8[0]["latency"] == 900 and rows8[0]["matched_by"] == "id=zeta-9-70b", rows8[0])
check("a row that was unrated and is met now is rated (`orb-4o-batch`)", rows8[1]["quality"] == 70.0 and rows8[1]["matched_as"] == "exact", rows8[1])
check("a row the index met and no longer meets loses that rating, not its measurements", rows8[2]["quality"] is None and rows8[2]["categories"] == {} and "matched_by" not in rows8[2] and rows8[2]["bench"] == 2, rows8[2])
check("an inherited rating stays when nothing meets the row, and gives way to the row's own when something does",
      rows8[3]["quality"] == 55.0 and rows8[3]["quality_inherited_from"] == "other-basket" and rows8[4]["quality"] == 41.0 and "quality_inherited_from" not in rows8[4], (rows8[3], rows8[4]))
check("an unrated row nothing meets is left alone", rows8[5] == {"id": "vendor/not-a-model", "quality": None, "categories": {}}, rows8[5])

print("-- 9. the index carries the names each key answers to (`quality-index-build.carry_names`)")
index9 = {"orb4o": {"overall": 70.0}, "zeta970b": {"overall": 60.0, "names": ["stale"]}, "hand": 41.0, "bare": {"overall": 50.0}}
qib.carry_names(index9, {"orb4o": ["orb-4o", "Orb 4o", "orb-4o", ""], "zeta970b": ["zeta-9-70b"], "hand": ["hand"]})
check("each entry lists its names, sorted, once; a hand-typed number and an entry with no name are left as they are",
      index9 == {"orb4o": {"overall": 70.0, "names": ["Orb 4o", "orb-4o"]}, "zeta970b": {"overall": 60.0, "names": ["zeta-9-70b"]}, "hand": 41.0,
                 "bare": {"overall": 50.0}}, index9)
check("`names` is no score: a matcher built over such an index rates as before", rating_match.Matcher(index9, {}).match("orb4o")[1]["overall"] == 70.0
      and "names" in rating_match.META)

print()
print("%d failed" % len(failed))
sys.exit(1 if failed else 0)
