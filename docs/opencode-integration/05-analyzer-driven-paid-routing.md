> **Design record (2026-11-17):** describes intent at the time; the code and [docs/contract.md](../contract.md) are authoritative.

# Analyzer-driven paid model routing

**Status:** implementation update, 2026-11-17. This note supersedes the earlier
specification's blanket rule that the plugin never dispatches premium models.

## Routing contract

In OpenCode Desktop 2.3.0, open the plugin Settings page and use **Scenarios**.
Each role has a free gateway lane selection and a premium model selection
qualified by its provider. Select the reasoning variant beside the premium model,
choose a routing policy, and save. These direct selections take precedence over
gateway lane mappings. Model credentials stay in OpenCode's provider settings.

Direct routes use the live OpenCode model catalog for tool support, context,
output limits, availability, and supported variants. Free selections require
explicit zero input and output prices in that catalog. Premium selections count
against the paid-session limit even when a provider grants included usage. A
missing gateway snapshot therefore does not prevent direct model routes.

Free roles follow the gateway lanes recommended by Assessment, unless the user
selects another gateway lane for that role. A missing gateway capability snapshot
does not select a model from another provider. Premium models are selected by
the user in the per-role selectors. Lane membership and ordering belong to the
gateway. The plugin gets lane capabilities automatically through the same
authenticated connection as Assessment.

Model selector keys use percent-encoded provider/model pairs. OpenCode 2.3.0
interpolates option values into quoted `data-key` CSS selectors, so raw JSON
pairs containing quotes cause a DOM `SyntaxError` when the list opens.

The Task Assessment service labels each stage `free`, `premium_preferred`, or
`premium_required`. The plugin uses that label together with the selected
routing policy and a fresh, trusted capability snapshot:

| Policy | `free` | `premium_preferred` | `premium_required` |
|---|---|---|---|
| `free_only` | free lane | free lane | blocked |
| `free_first` | free lane | free lane | paid lane, or manual checkpoint |
| `balanced` | free lane | paid lane, or free fallback | paid lane, or manual checkpoint |
| `quality_first` | free lane | paid lane, or free fallback | paid lane, or manual checkpoint |

Paid gateway routing requires a paid lane mapping for the stage role and the snapshot
must verify that lane as premium. Without a direct model or a verified gateway route, `premium_required` waits at a
manual checkpoint. A missing paid route for `premium_preferred` falls back to
a verified free route. An invalid/stale snapshot cannot authorize a paid run.

The single Scenarios section maps roles such as planner, implementer, reviewer,
and tester to gateway aliases and premium models. Free lane selectors list
discovered aliases with verified capabilities. The GUI displays no provider
credentials and provides no controls for changing a lane's constituent models.

Each lane also has an optional `generation.laneVariants` entry for its OpenCode
model variant, including the reasoning level when the model supports it. The GUI
lists variants advertised by the selected model. Changing the model clears its
previous variant. The runner forwards the choice to session creation in V2 and
to the prompt in V1, including retries and revisions. A missing entry uses the
model default. Use separate lanes for different role-specific reasoning levels.

`limits.maxPaidDispatches` bounds the number of paid child sessions in one run,
including retries and revisions (default 4, range 0–8). This counts sessions;
it is not a currency or token-spend cap. Set it to zero to disable paid
dispatches. This does not replace provider-side budgets, spend limits, or
approval gates.

## Previous rule

The original architecture audit documented zero premium dispatches and manual
handoff as the only paid path. That was the initial conservative implementation
and is superseded by this analyzer-driven routing contract, which follows the
user's clarified product requirement. The manual checkpoint remains available
when a paid route is not configured or capability cannot be verified.
