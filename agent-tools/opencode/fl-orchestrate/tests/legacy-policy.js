// Test helper for scenarios written before the routing policy was removed (2026-11-19).
//
// The runner no longer has a `policy`, a manual mode or an Assessment-driven paid start. Old scenarios express "this
// stage starts on a paid band" through policy balanced/quality_first or a premium_* model_tier; today that is a role
// whose roleBands leave free out (Start: paid straight away). This helper rewrites such a scenario's config:
//   - normalizeLegacyConfig: policy free_only -> escalation.mode never, mode manual -> ask (as on a real config load)
//   - policy balanced/quality_first + a premium_preferred/premium_required stage, or any premium_required stage
//     (unless paid is never): that stage's role gets roleBands ["included", "priced"] (Start paid)
import { normalizeLegacyConfig } from "../contracts.js";

const paidTier = (policy, tier) => tier === "premium_required" || ((policy === "balanced" || policy === "quality_first") && tier === "premium_preferred");
const flaggedRoles = (config, stages) => {
  if (normalizeLegacyConfig(config)?.generation?.escalation?.mode === "never") return new Set();
  return new Set(stages.filter((stage) => paidTier(config?.policy, stage?.model_tier)).map((stage) => stage.role));
};

// A role is paid for ALL its stages now (Start is per role). A scenario that mixed paid-tier and free-tier stages of one
// role gets its free-tier stages moved to another planning role (same agent, no paid Start) so it keeps meaning the same.
const FREE_SWAPS = ["researcher", "analyst", "scout", "explorer", "reporter"];
export function legacyStages(config, stages = []) {
  const roles = flaggedRoles(config, stages);
  let swap = 0;
  return stages.map((stage) => (roles.has(stage.role) && !paidTier(config?.policy, stage.model_tier) && FREE_SWAPS.length > swap
    ? { ...stage, role: FREE_SWAPS[swap++] } : stage));
}

export function legacyConfig(config, stages = []) {
  const normalized = normalizeLegacyConfig(config);
  const roles = flaggedRoles(config, stages);
  if (!roles.size) return normalized;
  const roleBands = { ...(normalized.generation?.roleBands ?? {}) };
  for (const role of roles) if (!roleBands[role]) roleBands[role] = ["included", "priced"];
  return { ...normalized, generation: { ...(normalized.generation ?? {}), roleBands } };
}
