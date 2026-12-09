# -*- coding: utf-8 -*-
"""Synthetic review rounds for `tests/reader-bar.py` (the replay): a fixed seed, invented model names and ratings, no room, task or chat id.

`data()` returns {"source", "judged", "models", "rounds"}, the shape the replay reads:
  models  per model the gateway's rating (`core_key`, `core_overall`) and the judge's (`judge_key_new`, `judge_new`); a model absent from it is unrated
  rounds  author_model, author_rating, author_shares, floor, model (the lane the round ran on), reviewer_model (the head the room was asked of),
          chain_alive / lane_served (what answered around the round), pool_alive ({lane: models} of the other reviewer lanes), strength, strength_clause
Rounds are built from scenarios, each aimed at one branch of the replay (the rule rescues a weak round with another reader, the asked head reads itself, the
reader the gateway rates is not strong by the judge, no reader on the lane but one on another, only the author's own model, one-shot review, nothing at all),
so that the shares between them stay near what a real deployment showed: about 43 % weak, and the rule leaving a few percent of them weak.
Run it as a script to print the counts.
"""
import collections
import random

SEED = 20261208
AUTHOR_TOLERANCE = 5.0
AGENT_LANES = ("strong", "reasoning", "review", "plan", "code")
ONE_SHOT_LANES = ("lead", "review-static", "auto", "last-chance")

QUILL, QUILL_ALIAS = "openai/Quill-27B", "openai/Quill/Quill-27B"                  # one deployment under two spellings
HELM, MISTRAL = "nvidia_nim/vend-a/helm-5-preview", "mistral/mistral-example-large"
# model -> (rating by the gateway, rating by the judge, index key); the judge rates `glint` lower than the gateway does
RATED = {QUILL: (69.2, 69.2, "quill27b"), QUILL_ALIAS: (69.2, 69.2, "quill27b"), HELM: (77.0, 77.0, "helm5preview"), MISTRAL: (71.0, 71.0, "mistralexamplelarge"),
         "nvidia_nim/vend-c/ember-4-flash": (74.0, 74.0, "ember4flash"), "gemini/gemini-example-flash": (70.0, 70.0, "geminiexampleflash"),
         "gemini/gemini-example-flash-lite": (57.0, 57.0, "geminiexampleflashlite"), "openrouter/vend-b/lumen-120b:free": (58.0, 58.0, "lumen120b"),
         "openai/relay-31-flash": (62.0, 62.0, "relay31flash"), "openai/glint-free": (66.0, 50.0, "glintfree"),
         "openrouter/vend-d/ridge-1:free": (45.0, 45.0, "ridge1"), "cohere/example-a-03": (40.2, 40.2, "examplea03")}
UNRATED = ["openrouter/vend-e/mystery:free", "openai/relay-unlisted"]
AUTHORS = {QUILL: [QUILL_ALIAS], HELM: [], MISTRAL: []}
# scenario -> (count, strength, clauses, lanes)
SCENARIOS = {
    "strong": (340, "strong", [""], AGENT_LANES + ONE_SHOT_LANES), "strong, the author's own model, nothing else at the bar": (40, "strong", ["same_model_fresh"], AGENT_LANES),
    "weak, rescued by another reader": (210, "weak", ["same_model_first", "same_model_first", "below_author"], AGENT_LANES),
    "weak, the asked head reads": (45, "weak", ["unknown"], AGENT_LANES),
    "weak, one-shot review": (3, "weak", ["below_author"], ("arbiter",)),
    "weak, reader the judge does not rate strong": (3, "weak", ["below_author"], AGENT_LANES),
    "weak, a reader on another lane": (7, "weak", ["unknown"], AGENT_LANES),
    "weak, only the author's own model anywhere": (20, "weak", ["same_model_first"], AGENT_LANES),
    "weak, no reader anywhere": (3, "weak", ["unknown"], AGENT_LANES)}


def model_row(rated):
    core, judge, key = rated
    return {"core_key": key, "core_overall": core, "judge_key_new": key, "judge_key_old": key, "judge_new": judge, "judge_old": judge}


def one_round(rng, scenario, strength, clause, lane):
    author = rng.choice(list(AUTHORS))
    spelled = rng.choice([author] + AUTHORS[author])
    rating = RATED[author][0]
    floor = rng.choice([55.0, 58.6, 59.2, 60.0])
    bar = max(floor, rating - AUTHOR_TOLERANCE)
    own = [author] + AUTHORS[author]
    shares = {spelled: 1.0}
    if rng.random() < 0.3:                                   # a second model wrote part of it: over the share minimum it is an author too
        other = rng.choice([m for m in AUTHORS if m != author])
        own += [other] + AUTHORS[other]
        shares = {spelled: 0.65, other: 0.35}
    good = [m for m, (core, judge, _k) in RATED.items() if core >= bar and judge >= bar and m not in own]
    below = [m for m, (core, _j, _k) in RATED.items() if core < bar and m not in own] + UNRATED
    glint = ["openai/glint-free"] if RATED["openai/glint-free"][0] >= bar > RATED["openai/glint-free"][1] else []
    reader = rng.choice(good) if good else None
    filler = rng.sample(below, 2)
    asked, chain, served, pool = None, [], [], {}
    if scenario.startswith("strong,"):                       # the asked head is the author's own model; the chain holds nothing at the bar
        asked, chain = spelled, [spelled] + filler
    elif scenario == "strong" and reader:
        asked, chain = reader, [reader, rng.choice(own)] + filler[:1]
    elif scenario == "weak, rescued by another reader" and reader:
        asked, chain = rng.choice([spelled, filler[0]]), [reader] + filler
        chain.append(spelled)
    elif scenario == "weak, the asked head reads" and reader:
        asked, chain = reader, [reader, spelled]
    elif scenario == "weak, reader the judge does not rate strong" and glint:
        asked, chain = filler[0], glint + [spelled] + filler[1:]
    elif scenario == "weak, a reader on another lane" and reader:
        asked, chain = spelled, [spelled] + filler
        pool = {rng.choice([ln for ln in AGENT_LANES if ln != lane]): [reader, spelled] + filler[:1]}
    elif scenario == "weak, only the author's own model anywhere":
        asked, chain = spelled, [spelled] + filler
        pool = {rng.choice([ln for ln in AGENT_LANES if ln != lane]): [spelled] + filler[1:]}
    else:                                                    # one-shot review, no reader anywhere, or no model fits this author's bar: nothing at the bar
        asked, chain = spelled, [spelled] + filler
    served = sorted(set(chain) | set(rng.sample(chain, 1)))
    return {"author_model": spelled, "author_rating": rating, "author_shares": shares, "chain_alive": sorted(chain), "floor": floor, "lane_served": served, "model": lane,
            "pool_alive": pool, "reviewer_model": asked, "strength": strength, "strength_clause": clause,
            "verdict": rng.choices(["ok", "changes", "diagnosis"], weights=[3, 7, 0.1] if strength == "weak" else [8, 1, 0.1])[0]}


def data():
    rng, rounds = random.Random(SEED), []
    for scenario, (count, strength, clauses, lanes) in SCENARIOS.items():
        rounds += [one_round(rng, scenario, strength, rng.choice(clauses), rng.choice(lanes)) for _ in range(count)]
    rng.shuffle(rounds)
    return {"source": "synthetic review rounds from tests/fixtures-gen/reader_bar_rounds.py (fixed seed): invented models and ratings, no ids of any real system",
            "judged": len(rounds), "models": {m: model_row(r) for m, r in RATED.items()}, "rounds": rounds}


if __name__ == "__main__":
    d = data()
    print(len(d["rounds"]), collections.Counter((r["strength"], r["strength_clause"]) for r in d["rounds"]))
