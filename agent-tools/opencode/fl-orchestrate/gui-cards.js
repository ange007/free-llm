// Lane cards for the Settings page. Pure and browser-safe (no node: imports); shared by v2.js (payload) and gui.tsx (view).
const DASH = "—";
// Weakest to strongest (docs/orchestration/01-free-llm.md 3.3).
const BASIS_ORDER = ["unknown", "declared", "configured", "inherited", "measured_direct", "measured"];
const LEGACY_BAND = { free: "free", premium: "priced" };
const BANDS = ["free", "included", "priced", "mixed", "unknown"];

const num = (value) => (Number.isFinite(value) && value > 0 ? value : null);
const text = (value) => (typeof value === "string" && value ? value : null);

export function weakestBasis(basis) {
  if (!basis || typeof basis !== "object") return null;
  let weakest = null;
  for (const value of Object.values(basis)) {
    const rank = BASIS_ORDER.indexOf(value);
    if (rank === -1) continue;
    if (weakest === null || rank < weakest) weakest = rank;
  }
  return weakest === null ? null : BASIS_ORDER[weakest];
}

// Small card for the payload: only what the page shows. `band` is the effective band already resolved by the server.
export function slimLaneCard(card, band = undefined) {
  if (!card || typeof card !== "object") return {};
  const caps = Array.isArray(card.capabilities) ? card.capabilities : [];
  const slim = {};
  const effective = band === undefined ? card.band : band;
  if (effective !== undefined && effective !== null) slim.band = effective;
  else if (card.band !== undefined) slim.band = "unknown";
  if (card.priceClass !== undefined) slim.priceClass = card.priceClass;
  for (const key of ["contextTokens", "headContextTokens", "outputTokens", "limitsComplete", "toolCall", "variantOf", "checkedAt"]) {
    if (card[key] !== undefined) slim[key] = card[key];
  }
  slim.capabilities = caps.filter((cap) => cap === "advanced_reasoning" || cap === "vision");
  if (Array.isArray(card.families)) slim.families = card.families.filter((f) => typeof f === "string").slice(0, 3);
  const basis = weakestBasis(card.basis);
  if (basis) slim.basis = basis;
  return slim;
}

// access: { floor: { contextTokens, outputTokens }, reasons: [gateway reason codes] }; all optional.
export function laneCardView(name, card, access = {}) {
  const c = card && typeof card === "object" ? card : {};
  const gate = access && typeof access === "object" ? access : {};
  const floor = gate.floor ?? {};
  const gateReasons = Array.isArray(gate.reasons) ? gate.reasons : [];
  const band = c.band !== undefined ? c.band : (LEGACY_BAND[c.priceClass] ?? null);
  const caps = Array.isArray(c.capabilities) ? c.capabilities : [];
  const context = num(c.contextTokens);
  const output = num(c.outputTokens);
  const reasons = [];
  if (gateReasons.includes("access_denied")) reasons.push("access_denied");
  if (gateReasons.includes("access_unverified")) reasons.push("access_unverified");
  if (band === "mixed") reasons.push("band_mixed");
  else if (!["free", "included", "priced"].includes(band)) reasons.push("band_unknown");
  if (c.limitsComplete === false) reasons.push("limits_incomplete");
  if (c.toolCall !== true) reasons.push("tools_unverified");
  if (context === null || context < (floor.contextTokens ?? 0)) reasons.push("context_insufficient");
  if (output === null || output < (floor.outputTokens ?? 0)) reasons.push("output_insufficient");
  return {
    name,
    band: BANDS.includes(band) ? band : DASH,
    context: context ?? DASH,
    headContext: num(c.headContextTokens) ?? DASH,
    output: output ?? DASH,
    tools: c.toolCall === true,
    reasoning: caps.includes("advanced_reasoning"),
    vision: caps.includes("vision"),
    families: Array.isArray(c.families) ? c.families.filter((f) => typeof f === "string").slice(0, 3) : [],
    basis: text(c.basis) ?? weakestBasis(c.basis) ?? DASH,
    checkedAt: text(c.checkedAt) ?? DASH,
    variantOf: text(c.variantOf) ?? DASH,
    reasons: [...new Set(reasons)],
  };
}
