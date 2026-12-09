"""One answer to "which published rating belongs to this deployment id", shared by every tool that asks.

Two hundred rated models were lost to name matching. Of 675 unrated chat deployments
in the live catalogue on 2026-09-23, 210 were in BenchLM and lost their rating only to the name: the
catalogue's `enrich()` and `provider-discover`'s `canonical()` were two slightly different exact matchers,
and eleven discovered services (zenmux, deepinfra, novita, huggingface, cline_pass ...) got nothing but an
exact copy of `overall` from another basket. Typical misses were `deepseek-v4-flash` against BenchLM's
`deepseek-v4-flash-0731`, `~deepseek/deepseek-v4-flash-latest`, `deepseek-v4-flash:0731` (an Ollama tag),
`deepseek-ai/DeepSeek-V4-Pro-0813` and dated ids such as `qwen3.8-max-0902` or `command-a-03-2025`.

`quality-index-build` writes the index and, next to it, `/etc/litellm/ratings/aliases.json`: every name each
index key is known by, and OpenRouter's public `/api/v1/models` rows (`id`, `canonical_slug`,
`hugging_face_id`, `name`). That listing is the mapping spine: `hugging_face_id` is the string NIM, DeepInfra,
Hugging Face and Novita use as their model id, and `canonical_slug` carries the snapshot a bare name hides.

A match is one of two kinds, and the kind travels with the rating:

  exact   the same model: equal names after canonicalisation, or a key followed only by a parameter
          count (`nemotron-3-ultra` + `550b-a55b`) or a precision tag (`-bf16`); the id spelled with fewer serving
          words (`respell`: `-instruct-fp8-fast`, `-batch`, an `instruct` inside the name); an id that is a key
          minus its precision tag or its flagship size (`_extending`); the same words in another order (`_bagged`)
  family  the same line, a different snapshot: `deepseek-v4-flash` (April) takes `deepseek-v4-flash-0731`; the
          same line served in a mode the sources do not rate by itself (`-thinking`, `-reasoning`, cut one at
          a time from the right, the nearest rated name first); a moving alias with no version (`x-flash-latest`)
          read as the line's newest release of the same size class (an unsized alias never takes a sized key).
          The values are multiplied by FAMILY_WEIGHT (0.85, the same discount `model-plan` gives an
          imputed score), because those are different releases.

Hard stops, never crossed: a size or variant qualifier (`lite`, `mini`, `nano`, `flash`, `8b` ...) that one
side has and the other does not. `gemini-3.5-flash-lite` does not inherit `gemini-3.5-flash`. A version keeps its dot
for an identity (`shape`): `x-2.5` and `x-3-5` are one version, `x-25` is another, though `flat` writes all three alike.
An index entry that rates nothing (`usable`) is never a match: it would end the search for a rated one.
The words each rule uses are the registry's `model_words` (`weights_tail`, `inline_noise`, `mode_tail`, `rating_variant`);
tests/identity-corpus.py holds this file's copies equal to them.

Our own measurement is not decided here. This module only says which published number a deployment answers
to; `model-plan` ranks, and a deny or a failed bench there is final whatever this returns.
"""
import json
import os
import re
import sys

import gateway_store                                               # (beside this module; it puts lib/ on the path) the one door to every JSON store
import identity                                                    # noqa: E402  (lib/: it asks this module for the model-name functions, see `set_names`)

identity.set_names(lambda: sys.modules[__name__])                  # `identity` names a model by `canon`, `unsnap` and `flat` here; it imports nothing upward

ALIASES = "/etc/litellm/ratings/aliases.json"
FAMILY_WEIGHT = 0.85

# Entry fields that describe the row rather than a category score: kept out of a catalogue row's
# `categories`, which `model-plan` reads by category name.
META = ("overall", "source", "updated", "evidence", "released", "family_key", "as_of", "stale",
        "sources", "names", "arena", "overall_raw", "aa")
# the category scores `model-plan` ranks a tier by (`rating_category`)
SCORED = ("coding", "reasoning", "agentic", "knowledge", "math", "instructionFollowing")

WEAKER = ("lite", "mini", "nano", "small", "tiny", "micro", "flash", "air", "haiku", "turbo", "fast",
          "distill", "vision", "omni", "coder", "code", "base", "guard")
# A tail that names the same weights in another precision or packaging
QUANT = re.compile(r"^(-(bf16|fp16|fp8|fp4|nvfp4|int4|int8|awq|gptq|gguf|mlx|q4|q8|w4a16|w8a8|hf|instruct|"
                   r"it|chat|latest|free|cloud|batch|thinking-off|fp8-fast|instruct-turbo|it-turbo))+$")
# The same words at the END of a name, to be cut (QUANT says whether a tail is only such words)
TAIL = re.compile(QUANT.pattern[1:])
# Words that may sit INSIDE a name without changing the weights (`mistral-7b-instruct-v0.3` is `mistral-7b-v0.3`): registry `model_words.inline_noise`
INLINE = ("instruct", "it", "chat")
# A mode a host serves the same line in (`x-thinking`): not the same weights, so a family match: registry `model_words.mode_tail`. `fast` is not one: it
# often names a smaller distilled model (`x-fast` is its own line), the reason it is among WEAKER.
MODE = ("thinking", "reasoning")
MODE_WORD = re.compile(r"-(?:%s)$" % "|".join(MODE))
# The tags an index key carries when it rates the same weights in another precision (registry `model_words.rating_variant`, flat)
RATING_VARIANT = ("nvfp4", "mxfp4", "fp4", "fp8", "fp16", "bf16", "int4", "int8", "w4a16", "w8a8", "awq", "gptq", "gguf", "mlx",
                  "q4km", "q4ks", "q5km", "q6k", "q80", "q8", "q4")
FLAT_VARIANT = re.compile(r"(?:%s)+$" % "|".join(sorted(RATING_VARIANT, key=len, reverse=True)))
# A flat tail that is a parameter count, with its active-parameter count: `120ba12b` (dots are gone, so only the shape is read)
FLAT_SIZE = re.compile(r"^(\d+)(?:\.\d+)?b(?:a\d+(?:\.\d+)?b)?$")
VERSION = re.compile(r"^v?\d+(\.\d+)*$")
SIZE_ONLY = re.compile(r"^(e?\d+(\.\d+)?[bmt]|a\d+(\.\d+)?b)$")
# A trailing snapshot or date: stripped only for a family match, never for an exact one
SNAPSHOT = re.compile(r"(-(\d{8}|\d{6}|\d{4}|\d{2}-\d{4}|\d{4}-\d{2}-\d{2}|\d{2}-\d{2}|preview|exp|"
                      r"experimental|latest|beta|alpha|rc\d*))+$")
SIZE_TAIL = re.compile(r"^-?(\d+(\.\d+)?)([bt])(-?a\d+(\.\d+)?b)?$")
SIZE_TOKEN = re.compile(r"(^|-)(e?\d+(\.\d+)?[bmt])(-|$)")


def canon(model_id):
    """The comparable form of an id: lower-case, no provider path, no `~`, no serving-only suffix.

    Keeps what tells models apart: the version, the parameter count and the variant. An Ollama tag is
    turned into the suffix it stands for (`:0731` is a snapshot, `:675b` a size); `:free`, `:latest`,
    `:cloud` and `:batch` are how it is served, not what it is.
    """
    s = str(model_id or "").strip().lower()
    s = s.split("/")[-1].lstrip("~")
    tag = ""
    if ":" in s:
        s, tag = s.split(":", 1)
        if tag in ("free", "latest", "cloud", "batch", "beta", "extended", "thinking", "online", "floor",
                   "nitro", "exacto"):
            tag = ""
    # `Command A+` is not `command-a`: a `+` flattened away made the March 2025 model take the score of its
    # successor (measured 2026-09-23), so it is spelled out before anything is stripped
    s = s.replace("+", "-plus").replace("_", "-").replace(" ", "-")
    if tag:
        s = "%s-%s" % (s, re.sub(r"[^a-z0-9.]+", "-", tag))
    s = re.sub(r"(-instruct|-it|-chat|-latest|-hf)+$", "", s)
    return s.strip("-")


_FREE_TAIL = re.compile(r"-free$")


def display_name(model_id):
    """The id as a person reads it: lower case, no vendor directory, no `~`, no `:tag`, no `-free` (a snapshot stays: it says which version). The name a
    table shows for a model whose rows are several ids (`x` and `x:free`); never an identity (`identity.model_key` is)."""
    name = str(model_id or "").lower().strip().lstrip("~").rsplit("/", 1)[-1].split(":", 1)[0]
    while True:
        shorter = _FREE_TAIL.sub("", name)
        if shorter == name or not shorter:
            return name
        name = shorter


def flat(s):
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


def dotted(name):
    """A canonical name with a dash between two numbers read as the dot it stands for: `x-3-5` and `x-3.5` are one version, `x-35` is another."""
    return re.sub(r"(?<=\d)-(?=\d)", ".", name)


YYMM = re.compile(r"(?<![\w.])((?:2\d|3\d)\.(?:0[1-9]|1[0-2]))(?![\w.])")


def shape(name):
    """`flat` that keeps the dot of a version (`x-2.5` is `x2.5`, `x-25` is `x25`): what two names must share for `flat` equality to be an identity.

    One exception, a release month: `25.08` (a year and a month, 20-39 and 01-12, two digits each side and nothing else around them) is `2508`, the way
    a vendor dates the same release (`codestral-2508` and «Codestral 25.08»). `2.5`, `3.10`, `26.1` or `40.08` are versions and keep their dot."""
    text = YYMM.sub(lambda m: m.group(1).replace(".", ""), dotted(str(name or "").lower()))
    return re.sub(r"[^a-z0-9.]", "", text)


def unsnap(name):
    """The name without its trailing snapshot or date, or None when it carries none."""
    stripped = SNAPSHOT.sub("", name)
    return stripped if stripped and stripped != name else None


def to_mmdd(name):
    """OpenRouter's permaslug dates a snapshot `-20260731`; BenchLM and the vendors write `-0731`."""
    m = re.search(r"-(20\d{2})(\d{2})(\d{2})$", name)
    return name[:m.start()] + "-" + m.group(2) + m.group(3) if m else None


def respell(name):
    """[(form, label)] other spellings of a canonical name that are the SAME weights: the serving or precision tail cut off (`-instruct-fp8-fast`,
    `-batch`), the words that sit inside a name cut out (`mistral-7b-instruct-v0.3` is `mistral-7b-v0.3`), both. None changes a version, a size or
    a variant word."""
    out = []
    cut = TAIL.sub("", name)
    if cut and cut != name:
        out.append((cut, "tail"))
    parts = name.split("-")
    inner = "-".join(p for i, p in enumerate(parts) if i == 0 or p not in INLINE)
    if inner != name:
        out.append((inner, "inline"))
        cut = TAIL.sub("", inner)
        if cut and cut != inner:
            out.append((cut, "inline+tail"))
    return out


def qualifiers(name):
    """The size and variant words in a canonical name, the ones a match must not add or drop."""
    toks = set(re.split(r"[-.]", name))
    out = {t for t in toks if t in WEAKER}
    out |= {m.group(2) for m in SIZE_TOKEN.finditer(name)}
    return out


def number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def usable(entry):
    """True when an index entry rates something: an overall or a category score (a plain number is a hand-typed overall).

    An EvalPlus-only row (a raw pass rate, no scale to put it on) is in the index and rates nothing: if it could be matched it would
    end the search, and `gpt-4-0125-preview` met such a row of `gpt-4` and was left with no rating while LMArena had its own."""
    if isinstance(entry, dict):
        return number(entry.get("overall")) or any(number(entry.get(c)) for c in SCORED)
    return number(entry)


class Matcher:
    """Built once per run from the index and the alias file; `match(id)` per deployment.

    `tiers` (default True) lets a mode (`x-thinking`) and a moving alias (`x-latest`) answer with the line they belong
    to. A deployment id is such a thing; a NAME in a rating source is a model of its own (a leaderboard's `x-thinking` is rated as `x-thinking`),
    so `quality-index-build` asks with `tiers=False` when it joins one source to another."""

    def __init__(self, index, aliases=None, tiers=True):
        self.tiers = tiers
        if aliases is None:
            aliases = load_aliases()
        self.index = {k: v for k, v in (index or {}).items() if isinstance(v, (dict, int, float)) and usable(v)}
        self.flat = {}
        for key, entry in self.index.items():
            self.flat.setdefault(flat(key), key)
        # every dashed name a key is known by: flattened keys cannot be un-snapshotted, names can
        self.family = {}
        self.names = {}
        self.dashed = {}
        self.bags = {}                    # the words of a name, sorted: `x-nano-3` and `x-3-nano` are one bag
        self.lines = []                   # (canonical name, key) of every named key: what a moving alias is resolved against
        self.by_shape = {}                # a name with its version dots kept -> key: `flat` alone would make `x-2.5` and `x-25` one
        self.shapes = {}                  # key -> the shapes of the names it is known by
        derived = []                      # spellings made from a name (an `instruct` taken out): they come after every key's own names
        for key, names in ((aliases or {}).get("names") or {}).items():
            if key not in self.index:
                continue
            for name in names or []:
                c = canon(name)
                # a name that IS the key (a hand-typed row) is the key's own flattened spelling, its dashes and dots already lost: no shape
                lost = c == key
                self._register(c, key, lost)
                derived.extend((f, key, lost) for f, label in respell(c) if label == "inline")
                base = unsnap(c) or c
                self.family.setdefault(flat(base), []).append((key, c))
                self.bags.setdefault(tuple(sorted(w for w in re.split(r"[-.]", c) if w)), set()).add(key)
                self.lines.append((c, key))
        for form, key, lost in derived:   # a derived spelling never shadows another key's own name, whatever the order of the keys
            self._register(form, key, lost)
        # OpenRouter: id and hugging_face_id both lead to the row, the row to its other names
        self.openrouter = {}
        for row in (aliases or {}).get("openrouter") or []:
            for field in ("id", "hugging_face_id"):
                value = row.get(field)
                if not value:
                    continue
                self.openrouter.setdefault(str(value).lower().lstrip("~").split(":")[0], row)
                self.openrouter.setdefault(flat(canon(value)), row)

    def _register(self, form, key, lost):
        self.names.setdefault(flat(form), key)
        if lost:
            return
        self.dashed.setdefault(flat(form), form)
        self.by_shape.setdefault(shape(form), key)
        self.shapes.setdefault(key, set()).add(shape(form))

    # -- candidates --------------------------------------------------------------------------
    def candidates(self, model_id):
        """[(canonical name, how it was reached)] in the order they are tried."""
        first = canon(model_id)
        out = [(first, "id")]
        raw = str(model_id or "").lower().lstrip("~").split(":")[0]
        row = self.openrouter.get(raw) or self.openrouter.get(flat(first))
        if row:
            row_id = canon(row.get("id"))
            for field in ("id", "canonical_slug", "hugging_face_id"):
                if row.get(field):
                    c = canon(row[field])
                    # the permaslug is trusted for the snapshot it adds and nothing else: `z-ai/glm-4.6v`
                    # has a permaslug without the `v`, and taking it matched a vision model to glm-4.6
                    if field == "canonical_slug" and flat(unsnap(c) or c) != flat(row_id):
                        continue
                    out.append((c, "openrouter:" + field))
                    mmdd = to_mmdd(c)
                    if mmdd:
                        out.append((mmdd, "openrouter:" + field))
            name = str(row.get("name") or "")
            if ":" in name:
                name = name.split(":", 1)[1]
            if name.strip():
                # «Command R+ (08-2024)»: the parenthesis is the snapshot, kept so it can only match as one
                out.append((canon(re.sub(r"\s*\(([^)]*)\)", r" \1", name.strip())), "openrouter:name"))
        seen, uniq = set(), []
        for c, how in out:
            if c and c not in seen:
                seen.add(c)
                uniq.append((c, how))
        # the same weights spelled with fewer serving words, after every spelling the id itself has
        for c, how in list(uniq):
            for form, label in respell(c):
                if form not in seen:
                    seen.add(form)
                    uniq.append((form, "%s:%s" % (how, label)))
        return uniq

    # -- the match ---------------------------------------------------------------------------
    def _lookup(self, c):
        """The key a name is, or None. A name is known by its shape first (`x-2.5` is not `x-25`); a key that has no names of its own
        (a hand-typed row) can only be met by its flat form."""
        key = self.by_shape.get(shape(c))
        if key:
            return key
        f = flat(c)
        key = self.names.get(f) or self.flat.get(f)
        return key if key and not self.shapes.get(key) else None

    def _same(self, head, name_flat):
        """True when the head of an id that flattens to `name_flat` has the shape of a name that does (or no name of it is known)."""
        known = self.dashed.get(name_flat)
        return known is None or shape(head) == shape(known)

    def match(self, model_id):
        """(index key, entry, kind, by) or None. `kind` is "exact" or "family".

        A moving alias (`~vendor/...`, `-latest`) names whatever the vendor points it at this week, so it
        is at best the family. Without a version number it is not even that: `gemini-pro-latest` met the
        2023 Gemini Pro on LMArena and `claude-fable-latest` a key that says nothing about which Fable.
        """
        raw = str(model_id or "").lower()
        moving = raw.split("/")[-1].startswith("~") or raw.startswith("~") or "latest" in raw
        if moving and not re.search(r"\d", canon(model_id)):
            return self._newest(model_id) if self.tiers else None
        hit = self._match(model_id)
        if hit and moving and hit[2] == "exact":
            hit = (hit[0], hit[1], "family", hit[3] + " (moving alias)")
        return hit

    def _newest(self, model_id):
        """A moving alias with no version in it (`vendor-flash-latest`) names the line's newest release this week. It is read as that: the
        key of the same line (the same words, a version or a dated snapshot besides) with the latest release date, as a family match.
        A line none of whose keys has a release date, or whose only key carries no version (`gemini-pro` of 2023 for `gemini-pro-latest`),
        is no answer. Neither is a line whose newest release has a size in its name while the alias has none (`gemma:latest` is the
        default size, not the newest of any): the alias is read only as an UNSIZED key, and only when no sized key is newer."""
        words = [w for w in canon(model_id).split("-") if w]
        newest, best = "", None
        for name, key in self.lines:
            base = unsnap(name) or name
            toks = base.split("-")
            if [t for t in toks if not VERSION.match(t) and not SIZE_ONLY.match(t)] != words:
                continue
            if not any(VERSION.match(t) for t in toks) and base == name:
                continue
            entry = self.index.get(key)
            when = str((entry.get("released") if isinstance(entry, dict) else "") or "")
            snap = re.search(r"-(20\d{2})(\d{2})(\d{2})$", name)
            when = when or ("%s-%s-%s" % snap.groups() if snap else "")
            if not when:
                continue
            newest = max(newest, when)
            if not any(SIZE_ONLY.match(t) for t in toks) and (best is None or when > best[0]):
                best = (when, key, name)
        if not best or best[0] < newest:
            return None
        return best[1], self.index[best[1]], "family", "id:latest:%s~%s (moving alias)" % ("-".join(words), best[1])

    def _match(self, model_id):
        cands = self.candidates(model_id)
        return self._steps(cands) or (self._moded(cands) if self.tiers else None)

    def _moded(self, cands):
        """The same line served in a mode (`x-thinking`): the name without it, as a family match. Exact names are tried first (`x-thinking` that
        the index has is `x-thinking`), so this is only reached for a mode no source rates by itself. One mode word is cut at a time from the
        right and the nearest name that is rated wins: `x-thinking-reasoning` is `x-thinking` when that is rated, else `x`."""
        for c, how in cands:
            base = c
            while True:
                cut = MODE_WORD.search(base)
                if not cut or cut.start() == 0:
                    break
                base = base[:cut.start()]
                hit = self._steps([(base, how + ":mode")] + [(f, "%s:mode:%s" % (how, label)) for f, label in respell(base)])
                if hit:
                    return hit[0], hit[1], "family", "%s:mode:%s~%s" % (how, base, hit[0])
        return None

    def _steps(self, cands):
        # 1. exact: the same name, through the id or through OpenRouter
        for c, how in cands:
            key = self._lookup(c)
            if key:
                return key, self.index[key], "exact", "%s=%s" % (how, key)
        # 2. exact: a key followed only by a parameter count or a precision tag. The count is a flagship's
        # (>= 100b), because «qwen3» + «8b» is a small sibling and not the model the key rates.
        for c, how in cands:
            f = flat(c)
            best = None
            for name_flat, key in list(self.names.items()) + list(self.flat.items()):
                if len(name_flat) < 6 or not f.startswith(name_flat) or f == name_flat:
                    continue
                if best and len(name_flat) <= len(best[0]):
                    continue
                best = (name_flat, key)
            if not best:
                continue
            head, tail = self._tail(c, best[0])
            if tail is None or not self._same(head, best[0]):
                continue
            if QUANT.match("-" + tail.strip("-")):
                return best[1], self.index[best[1]], "exact", "%s~%s+%s" % (how, best[1], tail)
            size = SIZE_TAIL.match(tail)
            if size and float(size.group(1)) >= 100 and not SIZE_TOKEN.search(self.dashed.get(best[0], "")):
                return best[1], self.index[best[1]], "exact", "%s~%s+%s" % (how, best[1], tail)
        # 2b. exact, the other way round: an index key that is the id plus a precision tag or a flagship's size, the one such model
        for c, how in cands:
            key = self._extending(c)
            if key:
                return key, self.index[key], "exact", "%s:extends=%s" % (how, key)
        # 2c. exact: the same words in another order (`x-nano-3-30b` and `x-3-nano-30b`)
        for c, how in cands:
            key = self._bagged(c)
            if key:
                return key, self.index[key], "exact", "%s:words=%s" % (how, key)
        # 3. family: strip a trailing snapshot from either side, never cross a qualifier
        for c, how in cands:
            base = unsnap(c) or c
            options = self.family.get(flat(base)) or []
            options = [(k, n) for k, n in options if qualifiers(unsnap(n) or n) == qualifiers(base)
                       and shape(unsnap(n) or n) == shape(base)]
            if not options:
                continue
            key, name = self._pick(options)
            return key, self.index[key], "family", "%s:%s~%s" % (how, base, name)
        return None

    def _extending(self, c):
        """The key of the one model that is `c` plus a precision tag, or plus a flagship's parameter count (>= 100b, the only size an unsized
        name can mean), or None. The index may hold only the quantised copy of a model (`x-30b-nvfp4`) or only its sized name (`x-120b-a12b`)
        while the provider says `x`. Another size after `c` (`x-8b` beside `x-120b`) makes `x` ambiguous; another word (`x-lite`) is a
        sibling and does not."""
        f = flat(c)
        if len(f) < 6:
            return None
        found = {}
        for name_flat, key in list(self.names.items()) + list(self.flat.items()):
            if len(name_flat) <= len(f) or not name_flat.startswith(f):
                continue
            known = self.dashed.get(name_flat)
            if known is None:
                # a flat name (a hand-typed key) has lost its dots: `deepseekv3.1671b` is not `deepseek-v3` plus 671b. Only a precision tag may follow.
                rest = name_flat[len(f):]
                if FLAT_VARIANT.sub("", rest):
                    continue
            else:
                # the rest is read from the name with its version dots: `x-3.5-128b` is not `x` plus `35128b`, nor `x-25-120b` `x-2.5` plus a size
                if not shape(known).startswith(shape(c)):
                    continue
                rest = shape(known)[len(shape(c)):].lstrip(".")
            core = FLAT_VARIANT.sub("", rest)
            if core and not FLAT_SIZE.match(core):
                continue                                   # another word after the name: a sibling, not a rival for this id
            found.setdefault(core, []).append((len(rest), key))
        sized = [core for core in found if core]
        if "" in found and not sized:
            core = ""
        elif "" not in found and len(sized) == 1 and int(FLAT_SIZE.match(sized[0]).group(1)) >= 100:
            core = sized[0]
        else:
            return None

        def rank(option):
            entry = self.index.get(option[1])
            entry = entry if isinstance(entry, dict) else {}
            return (option[0], entry.get("source") != "benchlm", -(entry.get("overall") or 0), option[1])
        return min(found[core], key=rank)[1]

    def _bagged(self, c):
        """The key whose canonical name has exactly the words of `c`, in any order, when that is one key (at least three words, one a number)."""
        words = [w for w in re.split(r"[-.]", c) if w]
        if len(words) < 3 or not any(ch.isdigit() for w in words for ch in w):
            return None
        keys = self.bags.get(tuple(sorted(words)))
        return next(iter(keys)) if keys and len(keys) == 1 else None

    @staticmethod
    def _tail(c, name_flat):
        """`(head, tail)` of `c`: the part that flattens to `name_flat` and the dashed remainder after it, or `(None, None)`."""
        acc = ""
        for i, ch in enumerate(c):
            if ch.isalnum():
                acc += ch
            if acc == name_flat:
                return c[:i + 1], c[i + 1:]
        return None, None

    def _pick(self, options):
        """Among snapshots of one line: the best-evidenced, then the newest release."""
        def rank(option):
            entry = self.index.get(option[0])
            entry = entry if isinstance(entry, dict) else {}
            return (entry.get("evidence") == "supported", str(entry.get("released") or ""),
                    entry.get("overall") or 0)
        return max(options, key=rank)


def load_aliases(path=ALIASES):
    data = gateway_store.read_json(path, {})
    return data if isinstance(data, dict) else {}


def rate(item, matcher):
    """Write a match onto a catalogue row: quality, categories, and how it was matched.

    Returns the kind ("exact"/"family") or None. A family match is discounted here, on the row, so every
    reader of the catalogue sees the same number; the published figure stays in `quality_published`.
    """
    hit = matcher.match(item.get("id"))
    if not hit:
        return None
    key, entry, kind, by = hit
    weight = FAMILY_WEIGHT if kind == "family" else 1.0
    if isinstance(entry, dict):
        overall = entry.get("overall")
        cats = {}
        for k, v in entry.items():
            if k in META:
                continue
            cats[k] = round(v * weight, 1) if isinstance(v, (int, float)) and not isinstance(v, bool) else v
    else:
        overall, cats = entry, {}
    # a row with no score at all (an EvalPlus-only row carries a raw pass rate and nothing the planner
    # ranks by) is not a rating; writing it would mark the deployment matched with nothing to show
    if not isinstance(overall, (int, float)) and not any(
            isinstance(cats.get(c), (int, float)) for c in SCORED):
        return None
    item["quality"] = round(float(overall) * weight, 1) if isinstance(overall, (int, float)) else None
    item["categories"] = cats
    item["matched_as"] = kind
    item["matched_by"] = by
    if isinstance(entry, dict) and entry.get("source"):
        item["rating_source"] = entry["source"]
    if weight != 1.0:
        item["rating_weight"] = weight
        item["quality_published"] = overall
    return kind


RATING_FIELDS = ("quality", "categories", "matched_as", "matched_by", "rating_source", "rating_weight", "quality_published")


def rerate(rows, matcher):
    """Rate again the rows of a catalogue basket that was carried over from the previous catalogue, with today's index and matcher.

    A basket `provider-discover` filed is rated once, when it is filed, and `model-catalog` keeps its rows as they are: on one gateway (2026-10-22) 576
    of the 1414 rated rows of those baskets differed by a point or more from what the index of the same day gives (ling-3.1-flash 66.0 against 73.6),
    and a better matcher reached none of them. A row the matcher meets now is rated afresh (its measured fields are not touched); one that was met by
    the index before and is not now loses that rating (a stale match must not stand); a row that inherited its rating from another basket, or has none,
    stays as it is unless the matcher meets it. Returns `(rated now, moved a point or more, lost)`."""
    new = moved = lost = 0
    for row in rows:
        if not isinstance(row, dict):
            continue
        was = row.get("quality") if isinstance(row.get("quality"), (int, float)) else None
        trial = {k: v for k, v in row.items() if k not in RATING_FIELDS and k != "quality_inherited_from"}
        trial["quality"], trial["categories"] = None, {}
        if rate(trial, matcher):
            row.clear()
            row.update(trial)
            now = row.get("quality")
            if was is None:
                new += 1
            elif isinstance(now, (int, float)) and abs(now - was) >= 1.0:
                moved += 1
        elif row.get("matched_by"):
            for field in RATING_FIELDS:
                row.pop(field, None)
            row["quality"], row["categories"] = None, {}
            lost += 1
    return new, moved, lost


if __name__ == "__main__":                                        # a look from the shell: rating_match.py <id>...
    idx = gateway_store.read_json(os.environ.get("QUALITY") or "quality-index", {})
    m = Matcher(idx)
    for mid in sys.argv[1:]:
        hit = m.match(mid)
        print("%-50s %s" % (mid, "-" if not hit else "%s %s (%s)" % (hit[2], hit[0], hit[3])))
