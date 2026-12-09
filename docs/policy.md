# The policy: every key in `providers.yaml`, and what it buys

`/etc/litellm/providers.yaml` is the one file a person edits. `config.yaml` — the thing LiteLLM actually
loads — is **generated** from it by `model-plan`, so editing the config is editing something that gets
overwritten. Start from [`policy/providers.example.yaml`](../policy/providers.example.yaml); `install.sh`
copies it into place on a first run and never touches it again.

Two halves of the file behave differently and it matters:

* **what a person decides** — which providers are allowed, what a lane is optimising for, what a quality
  floor is, what costs money. Yours to edit.
* **what the watchdogs write** — `deny`, `paused`, and the dated notes beside them. Every entry carries a
  reason and a date. Do not hand-edit these; the tool that wrote one is the tool that knows when to lift it.

Everything below is read by a tool in this repository. Where a key is absent, the tool says what it assumed.

## Which providers are in play

| key | what it does |
|---|---|
| `enabled` | the only providers considered at all. A provider with a key but not listed here is invisible. |
| `free_providers` | providers whose models may take the free-model quality relief (see `quality_relief`). |
| `paid` | a map of `provider: true/false`. **Everything here starts `false`.** |
| `paid_tiers`, `paid_fallback_only` | **legacy.** Lanes allowed to lead with a paid model at all; lanes where a paid model may appear but never first. Still read for the lanes that existed before `interactive` ([tiers.md](tiers.md)); a role's `paid` field in `litellm/lane_roles.py` (`roles:` block) is the current way to say it. |
| `local_models`, `local_floor`, `local_latency_ms` | the model everything falls back to when nothing else answers. Never rate-limited, always slow. |
| `midchain_unsafe` | providers that must not sit in the middle of a chain — typically ones whose failure mode is a long hang rather than an error. |

**The one mistake in this file that arrives as an invoice** is a paid provider *absent* from `paid:`.
Absent is treated as free capacity. `provider-audit` checks for exactly that and says so.

## Where a provider's models may be used

The `lanes:` block holds one setting per provider (its allowance basket) and per price class; `lane_policy.py` is
the one reader of it.

```yaml
lanes:
  openrouter:
    free: all             # where its FREE models may be used
    paid: strong_last     # where its PRICED models may be used (an unknown price counts as priced)
    order: 2              # its place among the `lead` / `last-chance` providers (1 first); absent = the back
```

A class takes `all` (every lane), `strong_last` (`lead` and `last-chance` only, no room lane), `last`
(`last-chance` only) or `off`. A basket `lanes:` does not name is read the old way, from `paid:`, `lead:` and
`last_chance:`, so a policy migrates one provider at a time. `roles:` overrides a field of a lane's role
(`roles: {code: {floor_q: 0.3}}`; the fields are listed in `litellm/lane_roles.py`). Two of them say how a lane ranks its routes and what it keeps apart
from: `weights` (`{rating: 1, speed: 0, capacity: 0, price: 0, reliability: 0}` ranks a lane by its rating alone; the shipped `review` role does, since a review is
judged by the reviewer's `overall` rating) and `apart_from` (`[strong]`: the lane's head and first links are not the model that heads `strong`, or that serves at least
half of its calls (`lane_served.serves`), where another model of its rating band - within five points of the best - can lead; `apart_penalty_slack`, default 4, is how
much more constrained than the head it replaces that model may be). The shipped `review` role is kept apart from `strong`, and `strong` (the rung a room on `code`
escalates to) from `code`. The lane's speed bound wins over keeping it apart: the rule picks only among models that may lead by the lane's head rules, its head bound
included, so where every other model of the band is over the bound the lane takes the same model as the lane it is kept apart from, and the plan says so.
`roles: {review: {weights: null, apart_from: []}}` puts the review lane back to the work lanes' scoring.
Every `external` role (`code`, `review`, `reasoning`, `plan`, `strong`, `fast`, `bulk`) has a derived `<lane>-free` variant for an external agent's key (see [tiers.md](tiers.md)):
`strict_free` (only rows of price class `free`), no rooms, the base lane's tier. `roles: {code-free: {disabled: true}}` is the one opt-out; the other fields written under a
variant's name are laid over it. `paid_variants: [code, review]` (a list of lane names, absent by default) adds `<lane>-paid` for those lanes: `paid: only` (rows of a class other than
`free` and nothing else), paid by design, no rooms. A legacy key (`paid_tiers`, `paid_fallback_only`, `require_tool_calls`, ...) never creates or changes a variant. `paid: only` may
also be written in `roles:`.
A provider the `capacity:` block does not name plans at the requests a day its registry entry declares (`limits.our_day`, else `limits.day`), not at 0.
`callers:` overrides the behaviour of a caller class (`litellm/caller_classes.py`: `agent`, `service`, `client`, `other`) with the fields `sticky` (true | false: kept on the link that holds its prompt
cache), `wait` (`chain`, a number of seconds, or 0 for never: how long a request that found its lane out of quota may sleep for a link's return) and `price` (`lane` | `client`):
`callers: {other: {wait: 0}}` keeps the master key and every key no class claims from waiting. Which key belongs to which class is `AGENT_CALLERS`, `SERVICE_CALLERS`, `CLIENT_CALLERS` in hooks.env.
Three more say what a lane asks of the model that heads it, and are data per role (owner, 2026-10-22: a model that is slow or has a small daily allowance is not weak - for a
planner, a reviewer or any lane that needs reasoning that is fine): `head_p95_max` (seconds a head's real p95 may be: unset, the standard `head_p95_seconds`, 60; `0`, none;
the shipped `plan`, `review`, `lead`, `arbiter`, `review-static` and `plan-paid` roles wait 300 s, a room's patience for one attempt, and `strong` and `reasoning`, which a room
waits on step by step, keep half the chain's clock, 120 s; a tier's own `head_p95_seconds` decides first; a lane whose bound is at or over the link timeout has the bound written as its head row's timeout and a chain budget of head + one link + 30 s on its rows - 270 s, 300 s and 450 s - which the gateway reads at call time; where a room runs steps on the lane, `plan` and `review`, the head row's timeout is also its first-token cut and leaves the next link its turn inside the room's patience, 300 - 30 - 120 = 150 s, with a 300 s budget, and `strong` and `reasoning` cut at their own 120 s bound, with a 270 s budget; the gateway cuts a streamed head of such a lane that has given no answer by then, and any stream, head or link, that has given none when its request's budget is spent), `needs_calls_per_day` (the requests a day a head must afford: unset
is `room` for a lane a room runs steps on, the lane's busiest-day volume raised to `room_lane_min_daily`, 300; `demand` is what the lane is really asked for over a week, its
fallbacks' calls counted, with the same headroom and no bar of its own - the shipped `plan` and `review`; a number is that many; a tier's own `min_capacity` decides first) and
`short_quota` (what a model whose allowance is under that need may do: `none` puts it behind in the chain, `link` keeps it in the chain at its rating's place without letting it lead, `head`
lets it lead, and the gateway's quota gate hands the lane to the next link when it is spent - the shipped `plan` and `review`). A route that answered the planner's probe slowly is
not sent to the tail of a lane whose head bound is longer than the standard one: what its real calls take is read against the lane's own bound. On any lane a
route that real traffic has timed (`LATENCY_MIN_CALLS`, 20 answered calls) is judged by those calls, never by its probe.
`roles: {review: {head_p95_max: null, needs_calls_per_day: room, short_quota: none}}` puts the review lane back to a work lane's bars. `measured_rating_shadow`
(default `true`) keeps `measured-rating` a record-only run; `measured_rating_included_daily` is the daily calls it may
spend per subscription account.

## What a lane is asking for

Under `tiers:`, one block per lane. The opt-in lane `vision` (only models whose row states image input; see [tiers.md](tiers.md)) exists only
when `tiers:` holds a `vision` block, and `model-plan` refuses to write it over a `vision` group you wrote yourself. Three keys are read:

| key | meaning |
|---|---|
| `want` | `quality`, `speed`, `balance` or `throughput` — what the sort optimises for. |
| `min_quality` | the floor a model must clear to **lead** the lane. `model-guard` may lower this one step, once per window, and puts it back. |
| `rating_category` | which score to sort by — `agentic` for anything that calls tools. |
| `request_tokens` | the request size this lane is judged at. `fast` and `bulk` are judged small on purpose. |

## What makes a candidate acceptable at all

| key | meaning |
|---|---|
| `min_context` | a window smaller than this cannot hold a real request. |
| `free_variant_min_context` | the smallest context window a row may have in a `<lane>-free` variant (default 8192); a variant also drops a row whose context or output limit is unknown. |
| `step_context_tokens` | the size a step is assumed to be when nothing has been measured. |
| `min_tool_rate`, `min_tool_rate_tail` | the share of requests that must come back as a real tool call — full rate for a chain head, `_tail` for the rest of the chain. |
| `require_tool_calls` | the lanes where a model that writes a tool call as prose is a failure, not a style. |
| `min_steps_per_minute` | throughput floor. |
| `prefer_rating_above` | above this rating, quality wins over speed in a tie. |
| `quality_relief` | how far the floor may bend for a **free** model, because the alternative is nothing. |
| `max_step_cost` | dollars per step, for anything paid. |
| `smart_first_tiers` | lanes where the strongest model leads even if a faster one would also pass. |
| `chain_depth` | how many links a chain gets. |
| `primary_share` | the share of a lane's traffic the head is expected to carry — used to size capacity. |
| `volume_reserve` | `{tiers: [...], min_capacity: N}`: lanes that must keep a reserve of daily capacity, so a burst does not empty the allowance the other lanes share. |
| `outcome_rank` | `off`, `shadow` (default) or `apply`: what a route's rooms achieved (`model-outcomes.json`: merged rooms per lane; `route-verdicts.json`: first-round review verdicts per model) orders routes of **equal rating**, and a route **clearly worse** than the rest of its lane (at least `outcome_min_rooms` rooms, Wilson gap) loses the head to a peer inside the 5-point rating band; a better class never lifts a route over a higher rating, and a rating outside the band always leads. Shadow prints the table and the heads it would change and moves nothing. `outcome_min_rooms` (default 8) is the evidence a route needs, `outcomes_fresh_hours` / `route_verdicts_fresh_hours` how old a file may be. |


A model with no measured tool call (`tool_call: false`) is excluded from every lane by default, whether
or not that lane is in `require_tool_calls` - the agent works by calling tools, and a model that only
talks about one is not a usable fallback. A lane whose role says `tools: false` in
[`litellm/lane_roles.py`](../litellm/lane_roles.py) is the exception: `review-static` (a static reviewer, one
completion over a pre-assembled bundle) and `arbiter` (judges disputed findings) never call a tool in the
loop, so a model that cannot is still eligible for them. Everything else about a candidate - FIM exclusion,
`deny`, `midchain_unsafe`, capacity - still applies unchanged.

`arbiter` alone (its role's `strict_rating`) additionally never admits a model with no quality rating at
all, even through the "proven at our size" bypass every other lane - `review-static` included - still has.
Measured live: `quality_relief` plus a high-capacity free model can drop a demanding lane's floor to the
`<= 60` line that bypass reads unconditionally, and an unrated model then answers one correctness probe and
out-scores a real 65-90-rated one on `arbiter`'s own composite score. `review-static`'s floor (55) already
sits under that line regardless of relief, so it keeps the bypass - closing it there too costs it deployment
diversity for no gain `arbiter` needs.

A local (Ollama) deployment is judged on its *real* window - one shared context size, set by host memory,
whatever the model's own catalogue entry claims - not on the claimed context alone (`local_window_fits` in
`litellm/modelplan/local.py`; `litellm/local_window.py` makes the router's pre-call check read the same
number). `local_floor` names the model every lane may fall back to.

## A head that fails its calls is held out at call time

`model-plan --adapt` (every five minutes) marks a deployment **failing on a lane** (`model_info.adapt.failing` on that lane's rows) when it answered under half of at least five calls there in the
last hour, or - asked fewer than five times there, as a head is once rooms have pinned the link that answered - when its last two calls there both failed and under half
of the hour answered; a failure is a timeout that was not a chain-budget cap (a 429 or a 5xx is `model-health`'s rest). It is marked as well when, with five or more calls, the share
of them that ran out their time with no answer (a stream with no first token by its row's timeout, a timeout, a call held until the client hung up) is clearly over
`timeout_max` - its Wilson lower bound is over it, so two timeouts of seven or five of thirty-seven do not mark, sixteen of thirty-three do; the share is read over the last `timeout_hours` (six) of the lane's calls as well as the hour, so a head a lane asks three times an hour is judged by its day's calls, not by an hour that never holds five: a head that answers half of its calls and holds the
other half for its whole timeout costs every call on the lane as much as one that fails outright. The mark is a gateway hold, not an input of the planner: the quota gate leaves a link marked failing on its lane out of that lane's candidate list at call time (read from config.yaml, so within seconds, with no plan and no restart), and the call goes to the next link; the planner does not read the mark, because it is load-dependent (a head carries the load, collects the refusals and loses the head), so the order of a chain never changes on it.
The hold is half open: one call per five minutes per (lane, link) still goes there - never a call that already has a pin, whose prompt cache is on the link it is pinned to - so the mark sees fresh calls and clears by the rules below as soon as the route answers; the lane's last live link (every other link marked, spent or held) stays usable. The link stays in its chain, in its place. A lane whose every link is marked holds none: the last live link is
never skipped. The mark is set at once, cleared after two hours once the route answers at least 65% of five or more calls with no more than `timeout_max` of them out of time, in the hour and in the `timeout_hours` window (or, with fewer, its last two answered), and let go after six hours with no calls to judge it by. The numbers are one
block, and the planner's demotion of a head that did not serve a lane's calls reads the same ones; every key is optional:

```yaml
head_failing:
  answered_min: 0.5      # the share of calls that must answer; a head under it fails
  restore_margin: 0.15   # a mark is cleared only at answered_min + this
  min_calls: 5           # calls in the window before the share counts
  window_minutes: 60
  dwell_minutes: 120     # a mark stands at least this long
  max_age_hours: 6       # a mark with no calls to judge it by is let go after this
  streak: 2              # with fewer than min_calls calls: this many failures in a row mark it, as many answers in a row clear it
  timeout_max: 0.10      # the share of calls that may run out their time (a Wilson lower bound over it marks; default 0.10); 0 = no timeout leg
  timeout_hours: 6       # the timeout leg reads the lane's calls over this many hours (at least window_minutes); 0 = the window alone
  cut_share: 0.25        # a boxed head cut at its box on more than this share of its calls in cut_minutes is failing (the box's own cuts count in no other leg); 0 = no cut leg
  cut_minutes: 30        # the short window the cut leg reads
  cut_min_calls: 8       # calls (answers, failures, cuts) in that window before the share counts
```

The cut leg exists because the time-box is chosen on the day's evidence and its cuts are no failure anywhere else: a provider that starts hanging after the box was chosen kept the head while every call
on the lane paid the box and then the next link (measured 2026-11-20 on one gateway: 29 cuts of about 70 calls in an hour, a 1-token probe on the lane at 51 s). It stays marked while the share is over the line and is cleared by the rules above.

## A new room starts on any fit link of its lane (`room_start`)

Before 2026-11-03 every new room of a lane started on the lane's head; under load the provider behind the head saturated (one morning: 54 of 305
calls cut at the stream deadline) and a provider with a paced or daily allowance spent it first and then waited. Now the planner writes, on the rows a
new room may start on, `model_info.room_start: {equal: w, rating: w, outcome: w, thompson: w, beta: [a, b]}`; the gateway (`room_sticky`) starts a room of the `agent` class with
no pin on the link a weighted rendezvous hash of its key picks among them, and that link is the room's **home**: the first answer pins the home, a pin
on another link returns to the home after `ROOM_STICKY_RETURN_SECONDS`, three falls move to the answer nearest the home, and a request that started
elsewhere and failed altogether releases the pin back to it. The same room picks the same link in every process and after a restart; a link that leaves
the set moves only its own rooms.

The set is the planner's (`stability.room_start_fit`), by the head's own bars: the head, and each link that `may_lead` admits (the floor, the head bound, an answer seen
lately, not marked failing) and that lies in the band of the row that heads the lane (its quality class or better, within `TIE_WINDOW` of its rating), with
no measured requirement missing, not spent, not the model of a lane it is kept apart from. The head's other bars are not asked of a link a room merely starts
on: no lead penalty, no time-box and no longer clock - a link that leads only at a box, or on a lane whose head row waits longer (`plan`, `review`: 300 s)
one slower than a link's timeout, is a start and runs under the usual 120 s link timeout (`writer.as_entry`). Each weight is multiplied by the share of its provider's day the lanes booked
before it left free (`limits.free_share`), and each link books its weight's share of the lane's demand (`lane_booking` per link), so the spread follows
the limits the plan books by. The gateway takes out what is held right now: a router cooldown, a quota hold (`quota_gate.keep`), a failing mark; a room
whose home is held picks again from what is left. Fewer than two fit links, a pinned head (`pin_head`), a client, a lane not listed: every room on the
head, as before. The weights are read from config.yaml at call time (`live_timeout.start_weights`) and need no restart (`gateway_store.PLANNER_INFO`).

```yaml
room_start:
  mode: thompson       # thompson (default; shadow until `thompson: apply`) | equal: one share each | rating: by the published rating | outcome: by
                       # the share of a route's rooms that merged (with `outcome_min_rooms`, else its rating) | off: every room on the head, exactly as before
  lanes: [code, plan]  # default: the room loop lanes (`lane_roles.loop_lanes`)
  ab: [equal, off]     # optional: each room gets one of these modes by a hash of its key alias (a concurrent A/B; fewer than two = none)
  outcome: shadow      # shadow (default): `outcome` starts rooms as `equal` and records where it would have sent them | apply
  thompson: shadow     # shadow (default): `thompson` starts rooms as `equal` and records its pick and draw | apply
```

**Thompson (`thompson`, 2026-11-05).** Each fit link carries, beside its weights, `beta: [a, b]`: the Beta posterior of its merge share on the lane - a
prior of 4 rooms at the lane's own merge share, plus the rooms the lane started on the link and how many merged (`outcome_rank.outcome_counts`; the
store's `since.lane_starts` when it carries the lane, else `lane_routes`). A new room draws a share from each link's posterior and starts on the highest
draw times the link's free share of its provider's day (the `thompson` weight). The draw is seeded by the room's key and the link, so a room draws the
same in every process and after a restart, and a link that leaves the set moves only its own rooms; a link with few rooms has a wide posterior and still
gets tried, a link whose rooms merge more gets more. Each link is judged against its own lane only. The planner books each link by the share of rooms its
draws win over 1,000 keys (`room_start.shares`) and prints it (`room start (thompson, picks as equal): ... beta 9.3/14.7 (thompson 38% of new rooms)`).
Rollback: `mode: equal` (the 11-03 behaviour, no draw read or stamped).

Why it is shadow. Replayed before it was written (2026-11-05; the rooms of 10-22..11-04, 607 settled (room, lane) starts, deleted rooms included, each
room counted for the route it started on; a hypothetical fit set of the routes that started 5+ rooms on the lane, because every stamped start of those
days had `fit: 0`). Merges per 100 rooms, the policy's shares fitted on one part and scored on the rest (out-of-bag bootstrap, 90 % band):

| lane (rooms) | today's starts | `equal` - today | `thompson` - today | `thompson` - `equal` | `thompson` on the store as written today - today |
|---|---|---|---|---|---|
| code (281) | 38.1 | -3.1 [-6.4, +0.7] | -5.7 [-14.1, +0.4] | -2.6 [-10.6, +2.4] | -1.8 [-11.2, +6.5] |
| strong (173) | 27.2 | -4.3 [-7.3, -1.8] | +3.6 [-5.6, +8.4] | +7.9 [+0.9, +12.8] | -3.0 [-12.1, +4.0] |
| bulk (61) | 23.0 | -0.9 [-5.1, +3.0] | -3.9 [-11.5, +0.8] | -3.0 [-10.8, +1.1] | -4.3 [-10.4, +2.0] |

No gain over the starts of that fortnight is outside the noise (they already went mostly to the best-merging route), and `thompson` beats `equal`
only on strong. The store as written today misleads it: `lane_routes` leaves out deleted rooms (44 % of code's rooms, 47 % of strong's, 14 of those
209 merged) and credits a room to the link it fell back to, so a link whose rooms were deleted reads 91 % merged where its starts merged 42 %.
Room switches per 100 calls (code 9.8, strong 15.0 in the window; 11.3 live) are mostly not the start's: of the code and strong switches 3,653 were
answered by the lane's own group with no failure between (`room_switches` kind `lane`: the return to the home or the router's choice inside the group),
1,705 by a fallback link and 102 after a failed request; reweighting the starts moves the rate by 1-2 per 100 either way (code 9.8 -> 8.1 under `thompson` on started rooms, 14.3 on the store as written; strong 15.0 -> 13.2).

A word it does not know, and an unquoted `off` (YAML reads it as false), is `off`. The booking follows the mode the policy picks by (an A/B with
`mode: off` books as before; a shadow mode books as `equal`). Each covered request carries `spend_logs_metadata.fl_room_start` - `mode`, `home`,
`home_model`, `start` (the group it started at), `fit` (how many links the set had), `first` (no pin before it: the room's first call or the first after
an idle release), while `outcome` or `thompson` is shadow `shadow`/`shadow_model` (the link it would have picked) and under `thompson` `draw` (the draw
of the link it picked or would have picked) - so an A/B is read per mode from the spend log. The planner prints each spread lane's set (`room start
(equal): 3 links ...`), and the served figure and the degraded flag judge a spread lane by its set (`lane_served.serves(row, families)`), not by one
model's half.

## A model's day is paced at the gateway (`day_pace`)

A model whose 429s named a per-day request limit (`model-limits.json`, `limits.requests.day`) is counted in its provider's day (`day_window`) by the
gateway's counter (`call_meter`), one count per call it starts. Once the day's limit is used it is held out of every lane until the day ends (a hold
with its reason, read by `lane_wait`, `room_sticky` and the cooldown view like a key at its limit); until 2026-11-04 `model-daily-cap` parked such a
model and re-planned the lanes. A model that used its whole day today or on one of the two days before is also **paced**: by any moment it may have
been sent `burst` of its limit plus the share of the limit the elapsed part of the day stands for, so it is not spent by the afternoon and refused
for the rest of the day (measured over 2026-10-28..11-04: the free account's 20-a-day models answered 82-96 % of their calls at 13-15 UTC with a 429;
the replay of that week paced, `tests/day-pace.py`: 5 %). A model that never uses its day is never paced. The count and the last day used whole
survive a restart of the proxy (the holds file). A request whose group the counter holds out whole waits for the hold's end as long as its caller's
class says (`callers: {agent: {key_wait: 10}}`; every other class 5 s, `KEY_RATE_WAIT_SECONDS`), else it goes on to the next link.

```yaml
day_pace:
  mode: on        # on (default) | off: no pace, the model is only held once its day's limit is used
  burst: 0.1      # the share of the day's limit that may go at once (at least one call)
```

## Capacity, and why it is per provider rather than per model

A daily allowance is usually a **provider's**, not a model's: NVIDIA NIM serves most of a large catalogue on
one quota, so when it is spent, three lanes with three different names stop at once.

| key | meaning |
|---|---|
| `capacity` | requests per day, per provider. |
| `provider_rpm`, `provider_tpm`, `provider_request_cap` | per minute and per day, per provider. A provider whose limit is declared one budget for the key - its registry entry says `limits.rpm_scope: key` (the figure is its `limits.rpm`), or the operator lists it in `key_scoped_providers` (the figure is its `provider_rpm`) - is held across ALL the lanes that use the key: the gateway counts each call once per key (`call_meter`) and takes a key at its limit out of the candidate lists until its oldest call is a minute old; the filter waits up to 5 s (`KEY_RATE_WAIT_SECONDS`) when that would leave a lane no deployment and the slot opens that soon, else the lane goes on to the next link; the call it lets through takes a place on the key first, so concurrent requests cannot all take the last one. A provider in `per_model_providers` is not held at the account, and a `provider_rpm` with no declared scope stays planning data: it divides the by-name groups' share and holds nothing. A model whose own 429s name no limit is recorded with the calls it carried (in flight, and in the last 60 s); from 5 readings, if the model also refuses what carries more than the limit they agree on (at least half of the calls sent above it), it is held at that limit - calls in flight or calls a minute - for 12 h after its last 429 (`model-limits.json`, `throttle`). A model that refuses at any load is not given a limit. |
| `model_rpm`, `model_tpm`, `model_capacity`, `model_request_cap` | the same, for the models that have their own limit. A substring matches a family (`gemma`, `gemini`). |
| `unknown_capacity_grace` | what to assume for a model nothing is known about, rather than refusing to route to it. |
| `probe_watch_below` | below this remaining capacity, stop spending it on probes. |
| `paid_daily_usd` | `{account: dollars}`: the most the owner lets an account charge in one day of the provider's own (`day_window`: its registry `adapter.day_zone`, UTC without one), at list price from the spend log. `quota-watch` (every five minutes) turns it into a window of the quota state; when today's spend reaches it the quota gate holds the account out of every lane until that day ends. Written by `provider-apply` (`usd_day` on the panel); no entry, no ceiling. |

## Which routes the tool-call bench measures

A lane that works by calling tools takes a model only once a tool call has been shown for it, and the nightly bench measured only
what was already in the config. A good model in no lane was never asked and so never admitted. `model-context-bench --candidates N`
closes that: besides the config pass it measures the `N` best-rated routes that **a room lane (or `lead`) would take if a tool call
were shown for them** and for which no verdict is current. No new policy key: the planner's own gates decide (`modelplan.candidates`
runs `eligible` and `lead_eligible` on a copy of each row with the tool evidence granted, so the lane's `min_quality`, its request
size, `deny`, `agent_unfit`, `exclude_providers`, the key, the provider's request cap and `lanes:` all apply as they do to a lane).

| what | rule |
|---|---|
| stale | a verdict (the gateway's `tools_ok`, else the provider's own `tools_ok_direct`) older than `--stale` days (default 14), or with no date, is renewed like a missing one. This is the age of every rated candidate, not only of the config's rows. |
| paid | a route whose price is not zero is a candidate only where `lanes:` / `paid:` lets that account spend (`priced_blocked`, the planner's rule); the bench's own `priced_refusal` is the last guard before a request. |
| pace and allowance | a provider whose allowance is spent or paced out today (the note a direct call would be refused with, `skipped: today's pace ...`) is reported skipped with that note and takes no slot; the batch is then weighed against the day's allowance by `budget_gate`, as the config pass is. |
| failing | a route whose tool call was measured failing is in no lane and is not a candidate; a provider that says it takes no tools is not either. |
| not served | a route neither path can ask because the provider answers 404/410, or a 400 that says there is no such model or provider (`has no provider supported`), is dated in its bench record (`not_served_when`, `_count`, `_note`) or read from `probe.json`'s verdict, and is asked again after 2, 7, 21 and then 60 days with each consecutive finding. A verdict obtained since lifts the mark. |

The planner reads the answer where it always read it, `bench-big.json`. Since a candidate is by definition in no deployment, the
gateway cannot be asked about it (`tools_ok` stays unwritten, `unrouted`) and the bench's answer is `tools_ok_direct`: the planner now
counts a direct call that came back as tool evidence where the gateway has no verdict (a gateway verdict always outranks it, and a direct
failure bars nothing), in the room lanes' tool check and in `lead`'s. Once the route stands in a lane the config pass asks it through the
gateway. `--dry-run` prints the choice and the gate's answer for each route and calls no model.

## What the watchdogs write

| key | written by | how it is lifted |
|---|---|---|
| `deny` | `model-guard`, `model-refusals`, `model-daily-cap`, `model-prune` | each entry carries its reason and date; the tool that set it clears it — a daily cap next day, a refusal when a padded probe answers. |
| `paused` | `model-daily-cap`, `quota-watch` | with the evidence: "4818 attempts today against a documented 1000 a day". A pause's `retry_after` is a date of the provider's own calendar (`day_window`): it ends when THAT calendar reaches it. `policy-drift` checks that a pause is actually being honoured. |
| `pin_head` | a person, with `until:` | a pin only works if the model also clears the lane's `min_quality`. That cost a month once. `litellm-unpin` lifts one whose free window has closed. |
| `agent_unfit` | a person, from experience | **the most expensive knowledge in this file.** A model here answers every probe perfectly and cannot carry a hundred-step task. No probe can find this; only a task that ran can. |

**How the first automated deny gets written:** `model-guard`, `model-refusals`, `model-daily-cap` and
`litellm-unpin` (when it re-denies a model whose pin expired) locate `deny:` in the policy text and splice
the new entry under it, as text rather than through `yaml.safe_dump` - every existing entry carries its own
`#` comments, and a dump round-trip throws those away. [`policy/providers.example.yaml`](../policy/providers.example.yaml)
ships `deny: {}`, flow style; each of the four writers normalizes that to block style before it
looks for the splice point, so a fresh install can record its first deny without any manual edit to the
policy first. Each also anchors the search on a line start (`^deny:`), not just the bytes `deny:`
anywhere in the file - `model-daily-cap` once matched a comment merely mentioning `deny:` and spliced an
entry into the wrong section entirely; all four carry that anchor.

## A head bound is soft by `bound_tolerance`

A head bound is soft by `bound_tolerance` (default 0.2; 0 is the strict bound): a route with 100 or more timed calls whose p95, as the lane reads it
(the step p95 inside its time-box where the lane boxes it), is at most that share over the bound counts as inside it, and is ranked by its rating like
any other. Only the p95 leg: the typical-call (p50) leg and the link-timeout class stay strict, and no row timeout moves, so a head in the band is still cut
at the lane's cut. A thinner record gets no band: its p95 carries a sampling error of 17-35%.

## The time-box cuts a link with no first token; a slow stream is a proposal (not built)

A route whose p95 is over the lane's head bound may still lead it when the planner cuts its link at a time-box (`timebox_max_cut_share`,
`timebox_min_stall_ratio`). A link is cut only while it has produced nothing, so what a box cuts is the calls whose **first token** is
later than the box: `model-reliability` writes that share as `_latency.deployments[route].ttft_over[cut]` (calls whose
`completionStartTime - startTime` took over `cut` seconds; `ttft` carries p50, p95 and max), and the planner admits and reports the box from it
("TTFT over 50 s: 12%"). A reliability file with no `ttft_over` is read from `over[cut]` (calls whose *total* seconds took over `cut`) as before.

Measured on one gateway the two shares differ a great deal: on a route with 4799 answers in three days, 13.6% took over 50 s in total and 0.3% had no
first token by then; 22 of 24 calls over 60 s had a normal first token and then ran under 15 tokens a second. That slow stream is **not** cut by the
box, and a step on such a route is as slow as its raw p95 says. `timebox` still reports the step p95 as the box (plus a fall, above a 5% cut share), as
it always did, so a route admitted on the first-token share can lead a lane whose real step is longer than the box. Two follow-ups are proposed,
neither is built:

* **A stall rule: built, log-only.** `stream_stall` (the pure rule) and `stream_deadline` (which asks it per chunk) stamp `stream_would_cut` (the rule:
  `first_answer`, `silence_chatty`, `silence_quiet`) and `stream_would_cut_s` (the second of the stream it tripped at) on `spend_logs_metadata`, next to the
  measurements `stream_first_chunk_s`, `stream_first_answer_s`, `stream_gap_max_s`, `stream_gaps_30`, `stream_gaps_60`, `stream_chunks`, `stream_answered`,
  and count them (`stream_deadline.WOULD_CUT`, a journal line, the hookstate note). `STREAM_STALL_MODE` is `log` by default; `apply` cuts a stream that
  has a fallback behind it (a chain link, or a lane head with a clock of its own) with the same pre-first-chunk exception the row timeout uses; `off` stops
  the rule. Limits (`hooks.env`): `STREAM_STALL_FIRST_ANSWER_S` 150, `STREAM_STALL_SILENCE_CHATTY_S` 45, `STREAM_STALL_SILENCE_QUIET_S` 120,
  `STREAM_STALL_QUIET_AFTER_S` 10. Measured 2026-11-20 (5,080 streamed calls, 4 days, one gateway): the 70 calls that never answered streamed reasoning
  chunks until a row timeout or the request budget ended them (median 684 chunks, longest gap 1-6 s, 191 minutes of rooms waiting), so a gap rule alone
  catches none of them; a deployment that goes quiet for 45-119 s and then answers had 85 of 846 completed calls over 45 s, so a 45 s silence cut for every
  stream would kill them. The class is what the stream showed (one wait over `quiet_after_s`, or no chunk yet = quiet), not a name. 150 s on first answer
  would have cut 0.56% of the completed calls (28 of 5,009) and 33 of the 70 unanswered ones. Switch `apply` on after a week of `log` in which
  the share of completed calls that carry `stream_would_cut` is under 1% and at least a third of the calls that carry it ended with no answer.
* **Admit a boxed route on the step it really costs.** With the gaps logged, the step p95 of a route boxed on `ttft_over` should be `box + fall`
  only for the calls the box cuts and the route's own total p95 for the rest.

## Checking your own edits

```bash
policy-drift        # is the applied config still obeying the policy?
chain-audit         # does every live chain satisfy the rules the policy claims to enforce?
provider-audit      # is each provider real, is its key variable the one the planner reads, is paid marked paid
model-plan          # what the planner would do, changing nothing
```

`policy-drift` exists because two decisions were being silently ignored at once: a `paused` provider whose
thirteen deployments were still in the config — 926 attempts, 0 successes in ten hours — and an
`agent_unfit` model holding six routing positions including a group primary.
