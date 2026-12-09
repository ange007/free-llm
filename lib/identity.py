# -*- coding: utf-8 -*-
"""One answer to "which provider is this", "which model is this" and "what does it cost", from the registry's data alone.

Every reader of a route, an endpoint, a spend row, a catalogue row or a store key used to decide for itself which provider it
named; they disagreed (twenty providers sit behind `openai/`, a port or a capital letter hid a host, a model and its free twin were
one). The functions here are pure: they take the merged provider registry (`Registry`, built by the caller from the shipped file and
the host's overlay - `merge_registry`) and the thing asked about, and read no file and no environment. A provider's quirk is a field
of its registry entry, a word list is `model_words`, and nothing below names a provider or a model.

The answer to "which provider" is a `Who`: the registry entry and HOW it was found (`by`). Only a `sure` answer may be filed, spent or
priced against; a host guess keeps every entry on the host as `candidates`, so a guard can treat them all as the one it was asked about.

  endpoint      the api_base is the entry's own (exact, or a request URL under it), after normalising scheme, host, default port, `/`
  env_template  the api_base matches an `env_derived` template of the entry (`{VAR}` stands for one path segment)
  prefix        the head of a written route (`litellm_params.model`) names one entry; a generic head names none
  named         an explicit provider field (a catalogue row, a store key, a spend row's `custom_llm_provider`) names the entry
  config        a route with a generic head that exactly one provider carries in the written config
  host          a host only one entry has, without a path to prove it      (not sure)
  host_owner    a host several entries share, resolved to the entry flagged `host_owner`   (not sure)
  lane          a failed request that never reached a deployment: it names a lane, no provider   (not sure; `Who.lane`, `spend_lane`)
  None          nothing says

A failed call's spend row is written by the gateway, not by the provider: its `api_base`, provider field and `model_id` can be the LAST link the
walk tried while its `model` is the link that failed, so on a failed row the route and the deployment the `model_id` joins to speak first and the
row's own endpoint last (`of_spend`). Every reader of the spend log asks `of_spend` / `spend_lane`, and takes its columns from `SPEND_SELECT`:
no other file names the provider column (tests/spend-row-identity.py holds that).
"""
import collections
import fnmatch
import hashlib
import json
import re
from urllib.parse import urlsplit


_names = None                              # `rating_match`'s `canon`, `unsnap`, `flat`: it reads stores, so it is handed in (`set_names`), never imported here


def set_names(loader):
    """`provider_map` and `rating_match` register a function that returns the `rating_match` module, which this stdlib-only helper may not import."""
    global _names
    _names = loader


def _rating_match():
    if _names is None:
        raise RuntimeError("identity: no model-name functions registered (import provider_map or rating_match first)")
    return _names()


SURE = frozenset(("endpoint", "env_template", "prefix", "named", "config"))
FREE, INCLUDED, PRICED, UNKNOWN = "free", "included", "priced", "unknown"
_SCHEME = re.compile(r"^[a-z][a-z0-9+.-]*://", re.I)
_TOKEN = re.compile(r"(\{[^{}/]+\})")


class Who(collections.namedtuple("Who", ("entry", "by", "candidates"))):
    """`(entry, by, candidates)`: the registry entry (or None), how it was found, and every entry that could be meant."""
    __slots__ = ()

    def __new__(cls, entry=None, by=None, candidates=()):
        return super(Who, cls).__new__(cls, entry, by, tuple(candidates))

    @property
    def sure(self):
        return self.entry is not None and self.by in SURE

    @property
    def lane(self):
        """True for the answer "a lane, no provider" (`spend_lane`): nothing was spent at anyone."""
        return self.by == "lane"


NONE = Who()
LANE = "lane"
PROVIDER_FIELD = "custom_llm_provider"            # LiteLLM's name for the label a call carries, and the spend log's column: written here and nowhere else
SPEND_SELECT = ("coalesce(api_base,'') AS api_base, coalesce(%s,'') AS provider, coalesce(model,'') AS model, coalesce(model_id,'') AS model_id, "
                "coalesce(model_group,'') AS model_group, CASE WHEN status = 'success' THEN 'success' ELSE 'failure' END AS status" % PROVIDER_FIELD)
SPEND_GROUP = "api_base, %s, model, model_id, model_group, status" % PROVIDER_FIELD     # the GROUP BY of a statement that selects SPEND_SELECT
_STEP = re.compile(r"-fb\d+$")


def carried_provider(*sources):
    """The label LiteLLM carries on a call (an event's kwargs, a deployment's params, a stream object): the first non-empty of `sources`, dicts or
    objects. A label to hand back to LiteLLM, never an answer to "which provider": that is `of_params` / `of_spend`."""
    for source in sources:
        value = source.get(PROVIDER_FIELD) if isinstance(source, dict) else getattr(source, PROVIDER_FIELD, None)
        if value:
            return str(value)
    return ""


class Key(collections.namedtuple("Key", ("product", "line", "family"))):
    """`product` the exact upstream id, `line` the product across snapshots, `family` the weights across providers (dashed strings)."""
    __slots__ = ()

    def flat(self):
        """The family with nothing but letters and digits: for matching an index key, never an identity (`x-2.5` and `x-25` are alike here)."""
        return _rating_match().flat(self.family)


def _word(value):
    return str(value or "").strip().rstrip("/")


class Entry(dict):
    """A registry row (a dict) with the spellings it goes by: `allowance`, `store`, `words` (its prefix words), `names`."""

    def __init__(self, row, generic):
        dict.__init__(self, row)
        raw = row.get("aliases")
        self.aliases = tuple(str(a) for a in raw if str(a or "").strip()) if isinstance(raw, (list, tuple)) else ()
        self.allowance = str(row.get("allowance") or row["id"])
        self.store = str(row.get("store_basket") or self.allowance)
        self.words = tuple(sorted({_word(row.get(key)) for key in ("prefix", "route_prefix")} - {""}))
        self.names = frozenset(({self.allowance, self.store, str(row["id"])} | set(self.aliases) | (set(self.words) - generic)) - {""})
        self.registry = None


class Registry(object):
    """Every lookup table, built once from the merged registry (shipped + the host's overlay)."""

    def __init__(self, merged):
        data = merged if isinstance(merged, dict) else {}
        self.data = data                                # the merged registry itself, for its top-level tables (model_quirks)
        rows = [row for row in data.get("providers") or [] if isinstance(row, dict) and row.get("id")]
        if not rows:
            raise ValueError("the provider registry lists no providers")
        end = data.get("endpoint") if isinstance(data.get("endpoint"), dict) else {}
        self.ports = {str(k).lower(): int(v) for k, v in (end.get("default_ports") or {}).items()}
        self.suffixes = sorted((str(s).rstrip("/") for s in end.get("request_suffixes") or [] if str(s).strip("/")), key=len, reverse=True)
        self.model_words = {k: tuple(str(w) for w in v) for k, v in (data.get("model_words") or {}).items() if isinstance(v, (list, tuple))}
        carriers = {}
        for row in rows:
            for key in ("prefix", "route_prefix"):
                if _word(row.get(key)):
                    carriers.setdefault(_word(row[key]), set()).add(row["id"])
        # a prefix word is generic when the registry declares it, or when two entries share it
        self.generic = {str(w) for w in end.get("generic_prefixes") or []} | {w for w, ids in carriers.items() if len(ids) > 1}
        self.entries = [Entry(row, self.generic) for row in rows]
        for entry in self.entries:
            entry.registry = self
        self.by_name = {}
        for spellings in (lambda e: (e.allowance,), lambda e: (str(e["id"]),), lambda e: e.aliases, lambda e: (e.store,)):
            for entry in self.entries:          # an allowance beats another entry's id; a former name never shadows a live one
                for name in spellings(entry):
                    self.by_name.setdefault(name, entry)
        self.by_word = {w: next(e for e in self.entries if w in e.words) for w in carriers if w not in self.generic}
        self.owner = next((e for e in self.entries if e.get("host_owner")), None)
        self._bases, self._hosts, self._templates, self._seen = {}, {}, [], {}
        for entry in self.entries:
            base = str(entry.get("api_base") or "").strip()
            if base.startswith("os.environ/"):
                self._bases.setdefault(base.rstrip("/"), []).append(entry)
            elif base:
                self._add(base, entry)
            for value in (entry.get("env_derived") or {}).values():
                self._add(str(value), entry)
            for host in entry.get("hosts") or []:
                parsed = self._parse(str(host))
                if parsed:
                    self._note_host(parsed[1], entry)
        words = [w for role in ("weights_tail", "rating_variant") for w in self.model_words.get(role, ())]
        self.tail = re.compile(r"(?:-(?:%s))+$" % "|".join(re.escape(w) for w in sorted(set(words), key=len, reverse=True))) if words else None
        self.free_tags = _band_tags(self.entries)

    # -- the tables ----------------------------------------------------------------------------
    def _add(self, url, entry):
        parsed = self._parse(url)
        if parsed is None:
            return
        base, host = parsed
        if "{" in base:
            body = "".join("[^/]+" if p.startswith("{") else re.escape(p) for p in _TOKEN.split(base) if p)
            self._templates.append((re.compile("^%s(?:/.*)?$" % body), entry))
        else:
            self._bases.setdefault(base, []).append(entry)
        self._note_host(host, entry)

    def _note_host(self, host, entry):
        if "{" in host:                              # a host built from a variable is matched by its template, not by name
            return
        rows = self._hosts.setdefault(host, [])
        if not any(row is entry for row in rows):
            rows.append(entry)

    def _parse(self, text):
        """`(base, host)` of an address: scheme and host lower-cased, the port dropped only where it is the scheme's default, no trailing
        `/` and no request path. A bare host is read as the scheme a request would use. None for what is no address."""
        text = str(text or "").strip()
        text = text if _SCHEME.match(text) else "https://" + text
        try:
            parts = urlsplit(text)
            host, port = parts.hostname, parts.port
        except ValueError:
            return None
        if not host:
            return None
        scheme = parts.scheme.lower()
        host = "[%s]" % host if ":" in host else host
        if port is not None and port != self.ports.get(scheme):
            host = "%s:%d" % (host, port)
        path = parts.path.rstrip("/")
        for suffix in self.suffixes:
            if path.endswith(suffix):
                path = path[:-len(suffix)].rstrip("/")
                break
        return "%s://%s%s" % (scheme, host, path), host

    def entry(self, name):
        """The entry a basket, id, former name or store name spells exactly, else None."""
        return self.by_name.get(str(name or "").strip())

    def by_prefix(self, word):
        """The entry a non-generic prefix word (or a name) names, else None: a generic word names nobody."""
        word = _word(word)
        return None if not word or word in self.generic else self.by_word.get(word) or self.by_name.get(word)

    def words(self, role):
        """The `model_words` of one role, as the registry lists them."""
        return self.model_words.get(role, ())

    def model_key(self, upstream_id, who=None):
        return model_key(upstream_id, who, self)

    @staticmethod
    def _one(rows, by):
        found = {row["id"]: row for row in rows or []}
        return Who(next(iter(found.values())), by, found.values()) if len(found) == 1 else Who(None, None, found.values())

    def endpoint(self, url):
        """The `Who` an endpoint address names: the exact base, a base it lies under (on a path boundary), an `env_derived` template, a
        host only one entry has, else the `host_owner` of a shared host with every entry of the host as candidates. Remembered per address
        (a planner run asks 10^5 times; the registry does not change under a `Registry`)."""
        text = str(url or "").strip()
        found = self._seen.get(text)
        if found is None:
            if len(self._seen) > 4096:
                self._seen.clear()
            found = self._seen[text] = self._resolve(text)
        return found

    def _resolve(self, text):
        if not text:
            return NONE
        if text.startswith("os.environ/"):           # another account's `NAME_2` .. `NAME_9` is its first account's `NAME` (`key_slots.slot_of`)
            import key_slots
            return self._one(self._bases.get(text.rstrip("/")) or self._bases.get(key_slots.slot_of(text.rstrip("/"))[0]), "endpoint")
        parsed = self._parse(text)
        if parsed is None:
            return NONE
        base, host = parsed
        found = self._one(self._bases.get(base), "endpoint")
        under = [b for b in self._bases if base.startswith(b + "/")] if found.entry is None else []
        if under:
            found = self._one(self._bases[max(under, key=len)], "endpoint")
        if found.entry is not None:
            return found
        for pattern, entry in self._templates:
            if pattern.match(base):
                return Who(entry, "env_template", (entry,))
        rows = self._hosts.get(host) or []
        if len(rows) == 1:
            return Who(rows[0], "host", rows)
        owner = [row for row in rows if row is self.owner]
        return Who(owner[0] if owner else None, "host_owner" if owner else None, rows)


def band_meters(entry):
    """The quota meters of a registry entry that count its FREE band alone (`free_only`: the free models draw on a daily band, the priced ones on a
    credit), or []."""
    quota = ((entry.get("adapter") or {}).get("quota") if isinstance(entry, dict) else None) or {}
    return [m for m in quota.get("meters") or () if isinstance(m, dict) and m.get("free_only")] if isinstance(quota, dict) else []


def _band_tags(entries):
    """The id suffixes that name a free band: the `*<suffix>` patterns of the `free_tier` of every account with a `free_only` meter (`*:free` gives
    `:free`), longest first - registry data, never typed in code."""
    tags = set()
    for entry in entries:
        spec = entry.get("free_tier") if isinstance(entry.get("free_tier"), dict) else {}
        for pattern in (spec.get("models") or ()) if band_meters(entry) else ():
            text = str(pattern)
            if text.startswith("*") and len(text) > 1 and not any(mark in text[1:] for mark in "*?["):
                tags.add(text[1:].lower())
    return sorted(tags, key=len, reverse=True)


def band_tag(reg, model):
    """The free-band tag `model` ends with (`Registry.free_tags`), else ''."""
    text = str(model or "").lower()
    return next((tag for tag in (reg.free_tags if reg is not None else ()) if text.endswith(tag)), "")


# ---------------------------------------------------------------------------------------------- which provider
def _named(reg, name):
    entry = None if _word(name) in reg.generic else reg.entry(name)
    return Who(entry, "named", (entry,)) if entry is not None else NONE


def _params_of(value):
    value = value if isinstance(value, dict) else {}
    return value.get("litellm_params") if isinstance(value.get("litellm_params"), dict) else value


def of_params(reg, params):
    """A written deployment's `litellm_params` (or a router deployment): the endpoint of its `api_base`, else the head of its model
    when that is no generic word, else nothing - a generic head with no known endpoint names no provider, and there is no owner of it."""
    params = _params_of(params)
    found = reg.endpoint(params.get("api_base")) if params.get("api_base") else NONE
    if found.sure:
        return found
    entry = reg.by_prefix(str(params.get("model") or "").partition("/")[0])
    return Who(entry, "prefix", (entry,)) if entry is not None else found


def _failed(row):
    """True for a spend row that says it failed (a row with no `status` is read as answered)."""
    return str(row.get("status") or "success") != "success"


def _reached(row):
    return bool(str(row.get("api_base") or "").strip() or str(row.get("model_id") or "").strip())


def spend_lane(row):
    """The lane a FAILED spend row is about, else None: the gateway logs a request that exhausted its lane under the lane's name (`model` is the
    lane or one of its `-fbN` steps, no route), whatever deployment fields the last link left on it. The name is the lane's (`model_group`, else
    `model`) without the step. A bare name that did reach an endpoint under a name of its own is a deployment, not a lane."""
    if not _failed(row):
        return None
    model, group = str(row.get("model") or "").strip(), str(row.get("model_group") or "").strip()
    if "/" in model or (model and model != group and _reached(row)):
        return None
    return _STEP.sub("", group or model) or "(unnamed)"


def known_endpoints(rows):
    """`{model_id: api_base}` from the rows that were answered: the endpoint a deployment's id really is at. A failed row's own `api_base` is not
    this: pass the map to `of_spend` as `known`."""
    out = {}
    for row in rows:
        if not _failed(row) and str(row.get("model_id") or "") and str(row.get("api_base") or ""):
            out.setdefault(str(row["model_id"]), str(row["api_base"]))
    return out


def _joined(reg, row, deployments):
    wanted = str(row.get("model_id") or "")
    for deployment in deployments or []:
        if wanted and wanted == str((deployment.get("model_info") or {}).get("id") or deployment.get("model_id") or ""):
            return of_params(reg, deployment)
    return None


def _of_failed(reg, row, deployments, known):
    """A failed row: the route's non-generic head, else the endpoint its `model_id` is known at (whatever the registry says of it), else the deployment its `model_id` joins to, else
    the row's own fields (the last link's, so a guess a caller with `known` or `deployments` never has to make)."""
    head, slash, _rest = str(row.get("model") or "").partition("/")
    entry = reg.by_prefix(head) if slash else None
    if entry is not None:
        return Who(entry, "prefix", (entry,))
    base = (known or {}).get(str(row.get("model_id") or ""))
    if base:                                                       # where this deployment answered: its row's own endpoint is not looked at, even when the registry does not know this one
        return reg.endpoint(base)
    joined = _joined(reg, row, deployments)
    return joined if joined is not None and joined.sure else None


def of_spend(reg, row, deployments=None, known=None):
    """A spend-log row: the endpoint of its `api_base` (a request URL is fine), else its own provider field when that is a non-generic
    name, else the deployment its `model_id` joins to, else the head of its `model` when that is a non-generic route word (a failed call
    logs the route and nothing else). `openai` in the provider field is never explicit.

    A FAILED row reads in another order (`_of_failed`; its endpoint and provider field are the last link's, measured: 12% of a week's failed
    routes had an `api_base` other than the one their `model_id` answered at), and one that names a lane and reached nothing is the lane
    (`Who.lane`, by `lane`): no provider. `known`: `known_endpoints(rows)`; `deployments`: the router's."""
    if _failed(row):
        if spend_lane(row) and not _reached(row):
            return Who(None, LANE, ())
        done = _of_failed(reg, row, deployments, known)
        if done is not None:
            return done
    found = reg.endpoint(row.get("api_base")) if row.get("api_base") else NONE
    if found.sure:
        return _conflict(reg, row, found)
    entry = reg.by_prefix(row.get(PROVIDER_FIELD) or row.get("provider"))
    if entry is not None:
        return Who(entry, "named", (entry,))
    joined = _joined(reg, row, deployments)
    if joined is not None:
        return joined if joined.sure else found
    entry = reg.by_prefix(str(row.get("model") or "").partition("/")[0])
    return Who(entry, "prefix", (entry,)) if entry is not None else found


def _conflict(reg, row, found):
    """`found` (the endpoint's answer for a spend row), unless the row's route names another provider by a non-generic head: a failed attempt
    of a fallback walk logs one link's `model` beside another's `api_base`. Such a row is no one's: not sure, both entries kept as candidates."""
    head = reg.by_prefix(str(row.get("model") or "").partition("/")[0])
    if found.entry is None or head is None or head["id"] == found.entry["id"]:
        return found
    return Who(None, None, (found.entry, head))


def of_row(reg, row):
    """A catalogue or measured row: its `provider` field alone. The id is not read, so a row `xai/grok-x` of an aggregator is the aggregator's."""
    return _named(reg, (row or {}).get("provider"))


def of_key(reg, key):
    """A `basket|model` store key: the basket alone."""
    return _named(reg, str(key or "").partition("|")[0])


def of_route(reg, route, deployments, lane=None):
    """A written route string. A non-generic head names its entry; a generic head only through the config: the deployments carrying exactly
    that route, the lane's own and its `-fbN` links first, and exactly one provider among them."""
    text = str(route or "")
    head = text.partition("/")[0]
    if head not in reg.generic:
        entry = reg.by_prefix(head)
        return Who(entry, "prefix", (entry,)) if entry is not None else NONE
    mine = [d for d in deployments or [] if _params_of(d).get("model") == text]
    own = re.compile(r"^%s(-fb\d+)?$" % re.escape(str(lane))) if lane else None
    for group in ([d for d in mine if own.match(str(d.get("model_name") or ""))] if own else [], mine):
        whos = {w.entry["id"]: w.entry for w in (of_params(reg, d) for d in group) if w.sure}
        if len(whos) == 1:
            entry = next(iter(whos.values()))
            return Who(entry, "config", (entry,))
        if whos:
            return Who(None, None, whos.values())
    return NONE


def account_of(who):
    """The basket (allowance) of the entry, else None."""
    return who.entry.allowance if who.entry is not None else None


def spend_account(who):
    """The account a report files a spend row under: a sure answer, or a host only one entry has (a log row's address on an older path of that host);
    None for anything less - a guess is never a provider's record."""
    return account_of(who) if who is not None and (who.sure or who.by == "host") else None


def names_of(who):
    """Every spelling of the provider; for an answer that is not sure, the union over every entry it could be (a guard fails closed)."""
    rows = (who.entry,) if who.sure else who.candidates
    return set().union(*(row.names for row in rows)) if rows else set()


def store_name(who):
    """The name a store files a record under, only for a sure answer: a guess is never written down."""
    return who.entry.store if who.sure else None


PUBLIC_SEP = ":"                                  # `<account>:<model>`: a lane group's name never holds it


def public_name(who, upstream_id, reg=None):
    """The name a person gives the gateway to reach ONE deployment: `<account>:<model>`, lower case. The account is the basket (`account_of`), the model
    is `model_key(...).product`, so two accounts serving one upstream id are two names, and a name is the same after every restart. None for an answer
    that is not sure, an account with no basket or a route with no model: such a deployment has no public name."""
    account = account_of(who) if who.sure else None
    product = model_key(upstream_id, who, reg).product if account else ""
    return ("%s%s%s" % (account, PUBLIC_SEP, product)).lower() if product else None


def is_public_name(name):
    """True for a name `public_name` made (a lane group and its `-fbN` steps never hold the separator)."""
    return PUBLIC_SEP in str(name or "")


def store_key(who, route):
    """`<store name>|<deployment key>`: the key a store files a deployment's record under - the account a sure answer names and the id the
    endpoint is asked for (`deployment_key` of the route with the account's prefix taken off once). Two providers serving one route string are
    two keys; two spellings of one deployment are one. None for an answer that is not sure or a route with no model: such a record is not keyed
    by guess (a reader falls back to the route as written)."""
    if who is None or not who.sure:
        return None
    model = deployment_key(route, who)
    return "%s|%s" % (who.entry.store, model) if model else None


def same(first, second):
    """True when two answers are one account."""
    return first.entry is not None and second.entry is not None and first.entry["id"] == second.entry["id"]


# ---------------------------------------------------------------------------------------------- which model
def upstream_id(who, route, reg=None):
    """The id the provider is asked for: `route` without the prefix `who`'s entry writes (case kept), taken off once; with no entry, without a head
    `reg` calls generic. The one reading of "strip the provider prefix" (a pool, a probe row, a store key, `model_key`)."""
    text = str(route or "").strip()
    head, slash, rest = text.partition("/")
    entry = who.entry if who is not None else None
    words = [w.lower() for w in entry.words] if entry is not None else (list(reg.generic) if reg is not None else [])
    return rest if slash and head.lower() in words else text


_strip = upstream_id                                   # the same rule, for the functions whose argument is named upstream_id


def model_key(upstream_id, who=None, reg=None):
    """`Key(product, line, family)` of an id. `product` is the id lower-cased with only the route prefix `who`'s entry writes removed:
    the vendor dir, every `:tag` and the tier stay, so a model and its free twin are two. `line` takes a trailing snapshot off the name
    (the tier tag stays). `family` is `rating_match.canon` with the weights-tail words of the registry's `model_words` taken off: the
    same weights at any provider, in any precision. `reg` defaults to the registry of `who`'s entry; with neither, only `canon` applies."""
    product = _strip(who, upstream_id).lower()
    name, colon, tag = product.rpartition(":")
    name, tag = (name, colon + tag) if colon else (product, "")      # the tier tag stays on the line, the snapshot before it goes
    rating_match = _rating_match()
    family = rating_match.canon(product)
    reg = reg or (who.entry.registry if who is not None and who.entry is not None else None)
    cut = reg.tail.search(family) if reg is not None and reg.tail is not None else None
    if cut and cut.start() > 0:
        family = family[:cut.start()]
    return Key(product, (rating_match.unsnap(name) or name) + tag, family)


_LETTERS, _PARTS = re.compile(r"[a-z]{4,}"), re.compile(r"[^a-z0-9]+")


def _repeats(org, name):
    """True when the directory `org` only repeats the family `name` starts with (`acme/acme3-7b`, `acme-ai/acme-3`, `acmeai/acme-3`): its first word is the
    name's leading letters (four or more), alone or with one or two run on, and any later word is one or two letters. `acme-labs`, `acmefun`, `lab` are others."""
    lead, words = _LETTERS.match(name), [word for word in _PARTS.split(org) if word]
    return bool(lead and words) and words[0].startswith(lead.group()) and len(words[0]) <= len(lead.group()) + 2 and all(len(w) <= 2 for w in words[1:])


def deployment_key(upstream_id, who=None):
    """The id a deployment goes by, lower-cased, with a directory that only repeats the family taken off (`Acme/Acme3-7B` is `acme3-7b`): the
    spellings a provider accepts for one deployment; two ids of one endpoint and key with the same answer are one route. The tier tag, a snapshot
    and the precision (`-fp8`) stay: `model_key` says the same weights, this says the same deployment. `who` takes off the route prefix its entry
    writes; without it a prefix (`openai/`) is a directory of its own and is left."""
    parts = _strip(who, upstream_id).lower().split("/")
    if len(parts) > 1 and _repeats(parts[-2], parts[-1]):
        del parts[-2]
    return "/".join(parts)


# ---------------------------------------------------------------------------------------------- what does it cost
def _pair(first, second):
    try:
        return (float(first), float(second)) if first is not None and second is not None else None
    except (TypeError, ValueError):
        return None


def _stated(row):
    """`(in, out)` a row states - a catalogue pair, a listing's `pricing`, or the cost fields the planner wrote (a prepaid row's zeros
    are no statement) - or None. Only zero against above-zero is read, so the unit does not matter. Spend is never a price."""
    pair = _pair(row.get("price_in"), row.get("price_out"))
    listed = row.get("pricing")
    if pair is None and isinstance(listed, (list, tuple)) and len(listed) == 2:
        pair = _pair(listed[0], listed[1])
    params = _params_of(row)
    if pair is None and not row.get("_prepaid"):
        pair = _pair(params.get("input_cost_per_token"), params.get("output_cost_per_token"))
    return pair


def tier_covers(spec, model_id):
    """True when a registry `free_tier` mapping lists `model_id` (an id with or without its vendor path, or an fnmatch pattern; any case)."""
    text = str(model_id or "").lower()
    for pattern in (spec.get("models") or ()) if isinstance(spec, dict) else ():
        want = str(pattern).lower()
        if want in (text, text.rsplit("/", 1)[-1]) or fnmatch.fnmatchcase(text, want):
            return True
    return False


def paid_row(account_paid, klass):
    """True for a PAID row: its account is one the owner's paid switch names AND its price class is not free (an included, priced or unknown row is)."""
    return bool(account_paid) and klass != FREE


def _kind(kinds, entry, ids):
    import key_slots                                      # every key of the provider, the first first: a kind is the account's answer (loaded like rating_match)
    for found in (kinds.get("%s|%s" % (key, ident)) for key in (key_slots.key_names(entry) if kinds else ()) for ident in ids):
        found = found.get("kind") if isinstance(found, dict) else found
        if found in ("free", "paid"):
            return found
    return None


ZERO_RATED = "zero_rated"          # the source of an included row its account rates at nothing (a subscription's 0x model): it moves no window
CLASSES = (FREE, INCLUDED, PRICED, UNKNOWN)


def _info_of(row):
    info = row.get("model_info") if isinstance(row, dict) else None
    return info if isinstance(info, dict) else {}


def _zero_rated(row, info):
    """True for a subscription's row the account rates at nothing: a listed price of zero (the catalogue's pair or a listing's `pricing`), or the
    catalogue's free flag (`free`, on a written deployment `model_info.free`) with no listed price. A written cost field is not read: an included
    row is written at zero too. A free flag beside a listed price is not (free credits are charged at list)."""
    listed = _pair(row.get("price_in"), row.get("price_out"))
    pricing = row.get("pricing")
    if listed is None and isinstance(pricing, (list, tuple)) and len(pricing) == 2:
        listed = _pair(pricing[0], pricing[1])
    if listed is not None:
        return not any(listed)
    return row.get("free") is True or info.get("free") is True


def price_class(subject, who, row=None, kinds=None, free_accounts=(), tier_open=None):
    """`(class, source)` of a model at a provider: `free`, `included`, `priced` or `unknown` (which policy treats as priced). The one answer to
    "is this row free": the planner's pool and lanes (`last_chance.row_is_free`), the last-chance guard (`entry_is_free`), the quota gate's spent
    holds and the client keys read it, nothing else decides.

    `subject` is the model id (or a row carrying it), `who` where it is served, `row` the catalogue row or written deployment with the
    facts (`free`, `included`, `_prepaid`, `price_in`/`price_out`, `pricing`, cost fields, a deployment's `model_info`), `kinds` the learned kinds
    `{"KEY|id": "free"|"paid"}` already judged fresh, `free_accounts` the owner's free providers, `tier_open` whether the account has answered.
    First match wins:

      0. the answer is not sure                                              unknown
      1. the id ends with the entry's tier marker (`adapter.catalog.free_marker`)   free (marker)
      2. the row is included or prepaid                                          included (row)
         the account bills flat / by subscription                               included (zero_rated where the row is flagged free: a 0x model; else account)
      3. the registry's free tier covers the id and the account has answered       free (free_tier), above a stated price too
         (`tier_open`, or a planned row the planner settled so: `_free_tier`)
      4. the id carries a free band's tag (`Registry.free_tags`) at any account     free (tag)
      5. the class the planner stamped on a written deployment (`model_info.price_class`, worked out by this function with the facts a gateway lacks)
      6. a stated zero                                                          free (price)
      7. a dollar-budget account                                                 free (budget)
      8. a stated price above zero (it outranks a free flag: free credits are charged at list)   priced (price)
      9. the row's flag: free / settled not free                                 free / unknown (flag)
     10. the learned kind for this key and this exact id                         free / priced (kind)
     11. a free, non-metered account, or a local one                             free (account / local)
     12. otherwise                                                               unknown
    """
    if isinstance(subject, dict):
        row, subject = row or subject, subject.get("id") or subject.get("model")
    row = row or {}
    if not who.sure:
        return UNKNOWN, "unsure"
    entry = who.entry
    raw = upstream_id(who, subject)
    product = raw.lower()
    adapter = entry.get("adapter") if isinstance(entry.get("adapter"), dict) else {}
    quota = adapter.get("quota") if isinstance(adapter.get("quota"), dict) else {}
    marker = str((adapter.get("catalog") or {}).get("free_marker") or "").lower()
    info = _info_of(row)
    if marker and product.endswith(marker):
        return FREE, "marker"
    if row.get("included") is True or row.get("_included") or row.get("_prepaid"):
        return INCLUDED, "row"
    if entry.get("class") == "subscription" or quota.get("billing") == "flat":
        return INCLUDED, (ZERO_RATED if _zero_rated(row, info) else "account")
    if (tier_open or row.get("_free_tier")) and tier_covers(entry.get("free_tier"), product):      # `_free_tier`: the planner found the tier open
        return FREE, "free_tier"
    if band_tag(entry.registry, product):
        return FREE, "tag"
    if info.get("price_class") in CLASSES:
        return info["price_class"], "stamped"
    stated = _stated(row)
    if stated is not None and not any(stated):
        return FREE, "price"
    if quota.get("billing") == "free" and any(isinstance(m, dict) and m.get("unit") == "usd" for m in quota.get("meters") or []):
        return FREE, "budget"
    if stated is not None:
        return PRICED, "price"
    if row.get("free") in (True, False):                   # a flag with no price: free, or settled not free (no price is no statement)
        return (FREE, "flag") if row["free"] else (UNKNOWN, "flag")
    kind = _kind(kinds, entry, (raw, product))
    if kind:
        return (FREE if kind == "free" else PRICED), "kind"
    metered = entry.get("free") is False or quota.get("billing") == "metered"
    if names_of(who) & set(free_accounts) and not metered:
        return FREE, "account"
    if entry.get("access") == "local":
        return FREE, "local"
    return UNKNOWN, "none"


def costs_nothing(klass, source=""):
    """True when a call on a row of this `price_class` answer moves no money and no metered window: a free row, or an included one its account
    rates at nothing (`ZERO_RATED`, a subscription's 0x model). Owner, 2026-11-10: such a model is `included` (no client's free row, paid on a paid
    account, behind the free rows), and keeps the place the account's free setting gives it - the lanes' `free`/`paid` key and a spent window's scope
    read this, not the class alone."""
    return klass == FREE or (klass == INCLUDED and source == ZERO_RATED)


# ---------------------------------------------------------------------------------------------- the registry itself
def merge_registry(shipped, local):
    """`shipped` with the host's `local` registry laid over it. Providers are matched by `id`: a local entry with an id the shipped
    registry has replaces those of its fields it names (the other fields stay), any other id is appended in the local file's order. Any
    other top-level key merges one level deep, the local value winning."""
    out = dict(shipped or {})
    for key, value in (local or {}).items():
        if key == "providers":
            continue
        out[key] = {**out[key], **value} if isinstance(value, dict) and isinstance(out.get(key), dict) else value
    rows = [dict(row) if isinstance(row, dict) else row for row in (shipped or {}).get("providers") or []]
    index = {row["id"]: place for place, row in enumerate(rows) if isinstance(row, dict) and row.get("id")}
    for entry in (local or {}).get("providers") or []:
        if not isinstance(entry, dict) or not entry.get("id"):
            continue
        if entry["id"] in index:
            rows[index[entry["id"]]] = {**rows[index[entry["id"]]], **entry}
        else:
            index[entry["id"]] = len(rows)
            rows.append(dict(entry))
    out["providers"] = rows
    return out


def registry_hash(data):
    """The sha256 of the registry's canonical JSON (sorted keys, no spaces), without its `_hash` and `_written` keys (the stamp of when a copy was
    published says nothing about what it holds): what two hosts compare."""
    body = {k: v for k, v in (data or {}).items() if k not in ("_hash", "_written")}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
