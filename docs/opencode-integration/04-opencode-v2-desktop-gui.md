> **Design record (2026-11):** describes intent at the time; the code and [docs/contract.md](../contract.md) are authoritative.

# OpenCode V2 port and Desktop settings

## What changed

The plugin package now exposes both the V1 `server` entry and the V2 `setup` entry. The V2 adapter translates session messages, child-session permissions, native tool results, interrupts, and diffs into the runner's existing contract. Orchestration rules remain in the shared runner.

The package also exports `./gui-experimental`, a native OpenCode Desktop Settings page. It lets a user:

- select a free gateway lane and a premium model with its reasoning variant in one Scenarios section;
- choose the routing policy;
- declare exact editable file paths and allowed check commands for managed write runs.

The GUI writes the private profile `~/.config/opencode/fl-orchestrate-settings.json` through a server RPC. The same path resolves under the user's home directory on Windows, macOS, and Linux. The profile cannot contain Assessment credentials. A saved profile is validated against the plugin configuration before it is accepted.

The gateway owns lane membership and ordering. The plugin selects an alias for a
scenario and receives its capabilities automatically from the Assessment
service's authenticated `GET /v1/task-capabilities`. The five-minute refresh and
24-hour fallback cache need no manual snapshot setup.

The gateway inventory includes lane groups and `model_group_alias` names. New
aliases permitted by the current gateway key are discovered automatically and registered in OpenCode's model catalog,
so the original plugin `generation.lanes` map does not limit the available lanes.
The Scenarios selectors show verified routes. The expandable lane availability
list shows every discovered name, including unsupported or unauthorized routes with reasons and
their context/output limits. For example, a small-context fallback or an unknown
output limit is visible even when it prevents selection for a managed stage.
The plugin checks the generation key's inventory through authenticated
`GET /v1/models`. Lane capabilities and key access are distinct checks. A lane
may be healthy on the gateway while the workstation key cannot invoke it.
These inventories are checked on settings entry and new runs, with a five-minute
in-process cache. Reopening Settings reloads the displayed inventory.

## Build and checks

From `agent-tools/opencode/fl-orchestrate`:

```sh
npm install --legacy-peer-deps
npm run build:gui
npm test
```

On Windows with a WSL checkout, `link-opencode.ps1` maps the checkout to a temporary drive for npm, stages the GUI build on the local Windows filesystem, copies back only the built GUI bundle, runs the test suite, and then verifies the global plugin symlink. The path comparison uses the filesystem path rather than PowerShell's provider-qualified path.

## Loading in Desktop

The global plugin entry must point at the plugin package directory, which contains `package.json`, rather than directly at `index.js`. Restart or reload OpenCode Desktop after linking or rebuilding so its V2 server and GUI loader pick up the package. The Desktop GUI API is marked experimental upstream and may need adjustments after OpenCode updates.

The npm CLI installed alongside Desktop can be a separate OpenCode version. The package keeps the V1 entry for that CLI; V2 Desktop requires the V2 entry and the GUI bundle.

## Verification status

The plugin unit suite covers the shared runner, settings profile, direct model routes, and native V2 server context. The GUI bundle was built with the OpenCode 2.3.0 plugin SDK. The installed 2.3.0 CLI loaded the server and GUI entries, and a live read-only managed run reached `done` after Task Assessment and a child read of README.md. The Settings RPC loaded the actual model catalog and saved the role selections. The Desktop window still needs a reload to display the rebuilt GUI.

See [analyzer-driven routing](05-analyzer-driven-paid-routing.md) for policy semantics and session limits. Keep directory backups under `~/.config/opencode/plugin-backups`, outside the plugin discovery directory.
