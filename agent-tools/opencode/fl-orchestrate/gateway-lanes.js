import { validateCapabilitySnapshot, laneBand } from "./contracts.js";
import { CAP_FLOOR } from "./runner.js";
import { readBoundedJson } from "./capabilities.js";

export function resolveGatewayLanes(config, snapshot, nowMs = Date.now(), allowedModels = undefined) {
  const checked = validateCapabilitySnapshot(snapshot, {
    maxAgeSec: config.generation?.capabilityMaxAgeSec ?? 86400, nowMs,
  });
  const configured = config.generation?.lanes ?? {};
  const models = { ...(checked.ok ? Object.fromEntries(Object.keys(checked.lanes).map((name) => [name, name])) : {}), ...configured };
  const capabilities = {};
  const lanes = {};
  for (const [name, model] of Object.entries(models)) {
    const cap = checked.ok ? checked.lanes[model] : null;
    const reasons = [];
    if (!cap) reasons.push(checked.ok ? "missing_lane" : "snapshot_unavailable");
    else {
      if (allowedModels === null) reasons.push("access_unverified");
      else if (allowedModels && !allowedModels.has(model)) reasons.push("access_denied");
      if (laneBand(cap) === null) reasons.push("price_unverified");
      if (cap.toolCall !== true) reasons.push("tools_unverified");
      if (!(cap.contextTokens >= CAP_FLOOR.contextTokens)) reasons.push("context_insufficient");
      if (!(cap.outputTokens >= CAP_FLOOR.outputTokens)) reasons.push("output_insufficient");
      capabilities[name] = cap;
    }
    lanes[name] = { ...cap, model, usable: reasons.length === 0, reasons };
  }
  return {
    config: { ...config, generation: { ...config.generation,
      lanes: Object.fromEntries(Object.entries(models).filter(([name]) => !lanes[name].reasons.some((reason) => reason === "access_denied" || reason === "access_unverified"))) } },
    snapshot: checked.ok ? { ...snapshot, lanes: capabilities } : snapshot,
    lanes,
    minimums: CAP_FLOOR,
  };
}

// The generation provider's endpoint and key, as OpenCode holds them for the managed provider (null when not configured).
export function generationSource(models, providerID) {
  const source = (Array.isArray(models) ? models : []).find((model) => model.providerID === providerID && model.settings?.baseURL && model.settings?.apiKey);
  return source ? { baseURL: source.settings.baseURL, apiKey: source.settings.apiKey } : null;
}

export async function readGatewayAccess(models, providerID, fetchImpl = globalThis.fetch) {
  const found = generationSource(models, providerID);
  if (!found) return null;
  const source = { settings: found };
  try {
    const url = new URL(source.settings.baseURL);
    if (!["http:", "https:"].includes(url.protocol) || url.username || url.password) return null;
    url.pathname = url.pathname.replace(/\/$/, "") + "/models";
    url.search = "";
    url.hash = "";
    const response = await fetchImpl(url, { headers: { Authorization: `Bearer ${source.settings.apiKey}` }, redirect: "error", signal: AbortSignal.timeout(6000) });
    if (!response.ok) return null;
    const inventory = await readBoundedJson(response);
    if (!Array.isArray(inventory.data) || !inventory.data.every((model) => typeof model.id === "string")) return null;
    return new Set(inventory.data.map((model) => model.id));
  } catch {
    return null;
  }
}

export function authorizedModels(models, providerID, allowedModels) {
  return models.filter((model) => model.providerID !== providerID || allowedModels?.has(model.id));
}

const PUBLIC_NAME = /:|-fb\d+$/;

// OpenCode provider.models entry (config schema: limit/tool_call/reasoning/modalities/cost, see
// @opencode-ai/sdk dist/gen/types.gen.d.ts Config.provider.models) for a managed-path lane, or null.
// Explicit user fields always win; only missing ones are filled from the card (guaranteed minimum limits).
export function laneModelEntry(name, card, existing) {
  if (typeof name !== "string" || PUBLIC_NAME.test(name) || !card || typeof card !== "object") return null;
  const band = laneBand(card);
  if (band === null || card.toolCall !== true) return null;
  if (!(card.contextTokens >= CAP_FLOOR.contextTokens) || !(card.outputTokens >= CAP_FLOOR.outputTokens)) return null;
  const caps = Array.isArray(card.capabilities) ? card.capabilities : [];
  const fill = { name, tool_call: true, limit: { context: card.contextTokens, output: card.outputTokens } };
  if (caps.includes("advanced_reasoning")) fill.reasoning = true;
  if (caps.includes("vision")) fill.modalities = { input: ["text", "image"], output: ["text"] };
  if (band === "free") fill.cost = { input: 0, output: 0, cache_read: 0, cache_write: 0 };
  const user = existing && typeof existing === "object" ? existing : {};
  const merged = { ...fill, ...user };
  for (const key of ["limit", "modalities", "cost"]) {
    if (fill[key] && user[key] && typeof user[key] === "object") merged[key] = { ...fill[key], ...user[key] };
  }
  return merged;
}

export function gatewayModels(existing, snapshot) {
  if (!existing.length || !snapshot) return existing;
  const template = existing[0];
  const models = new Map(existing.map((model) => [model.id, model]));
  for (const [name, cap] of Object.entries(snapshot.lanes)) {
    const prior = models.get(name);
    if (prior) {
      // user-declared lane: fill only a missing limit (runtime models cannot tell explicit from defaulted fields)
      const entry = laneModelEntry(name, cap, prior.limit?.context > 0 && prior.limit?.output > 0 ? { limit: prior.limit } : undefined);
      if (entry && !(prior.limit?.context > 0 && prior.limit?.output > 0)) models.set(name, { ...prior, limit: { ...prior.limit, ...entry.limit } });
      continue;
    }
    const entry = laneModelEntry(name, cap);
    if (!entry) continue;
    models.set(name, { ...template, id: name, modelID: name, name,
      capabilities: { ...template.capabilities, tools: true, ...(entry.reasoning ? { reasoning: true } : {}),
        ...(entry.modalities ? { input: entry.modalities.input, output: entry.modalities.output } : {}) },
      variants: [], cost: entry.cost ? [{ input: 0, output: 0, cache: { read: 0, write: 0 } }] : [],
      limit: { ...template.limit, ...entry.limit },
    });
  }
  return [...models.values()];
}
