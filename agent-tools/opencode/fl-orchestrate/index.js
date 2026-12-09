// fl-orchestrate / index.js
// Plugin entry for OpenCode Desktop 2.x (V2 module shape): the default export is { id, setup }, built by
// Plugin.define(V2Plugin) from ./v2.js, which owns the tool, RPC, managed agents/commands and the RunManager.
// No chat/permission hooks (spec 11), no provider/auth hooks, no credentials in code or logs.
// The legacy 1.x `server` export was removed: the V2 core decodes the default export strictly and the 1.x loader is no longer used.

import { Plugin } from "@opencode/plugin";
import V2Plugin from "./v2.js";

export const ID = "fl-orchestrate";

export default { ...Plugin.define(V2Plugin), id: ID };
