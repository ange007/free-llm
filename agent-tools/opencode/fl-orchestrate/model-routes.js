import { isTieredRoute } from "./contracts.js";
import { directLaneName } from "./route-migration.js";

// Per-1M-token prices from the host catalog entry: V1 shape cost.{input,output,cache_read}, V2 shape
// cost.{input,output,cache.read} (an array = tiers; the first entry is the base price). A field the catalog does not
// state is absent, never guessed.
export function catalogPrices(model) {
  const cost = Array.isArray(model?.cost) ? model.cost[0] : model?.cost;
  if (!cost || typeof cost !== "object") return null;
  const num = (v) => (typeof v === "number" && Number.isFinite(v) && v >= 0 ? v : undefined);
  const out = { input: num(cost.input), cacheRead: num(cost.cache_read ?? cost.cache?.read) };
  return out.input === undefined && out.cacheRead === undefined ? null : out;
}

// Does the host catalog say this model accepts image input? V1 shape: capabilities.input.image === true (modalities.input
// may also list "image"); V2 shape: modalities.input or capabilities.input as a list containing "image". Nothing stated -> false.
export function acceptsImageInput(model) {
  const listed = (v) => Array.isArray(v) && v.includes("image");
  const input = model?.capabilities?.input;
  return input?.image === true || listed(input) || listed(model?.modalities?.input) || listed(model?.capabilities?.modalities?.input);
}

// Resolve explicit role selections against OpenCode's current model catalog.
// Gateway aliases continue to use their separately verified snapshot.
export function resolveModelRoutes(config, models) {
  const generation = config.generation ?? {};
  const next = { ...generation, lanes: { ...generation.lanes }, laneProviders: { ...generation.laneProviders } };
  const lanes = {};
  // Registers one direct model as a dispatchable lane. `band` is free | included | priced.
  const register = (role, label, choice, band, lane) => {
    const model = models.find((item) => item.providerID === choice.providerID && item.id === choice.modelID);
    if (!model || model.enabled === false) throw new Error(`${role}: selected model is unavailable (${choice.providerID}/${choice.modelID})`);
    const variants = Array.isArray(model.variants) ? model.variants.map((item) => item.id) : Object.keys(model.variants ?? {});
    if (choice.variant && !variants.includes(choice.variant)) throw new Error(`${role}: model variant ${choice.variant} is unavailable`);
    const costs = Array.isArray(model.cost) ? model.cost : model.cost ? [model.cost] : [];
    if (band === "free" && (!costs.length || !costs.every((cost) => cost.input === 0 && cost.output === 0)))
      throw new Error(`${role}: choose a model with verified zero input/output prices for the free route`);
    if (model.capabilities?.tools !== true || model.limit?.context < 8192 || model.limit?.output < 2048 ||
        !Number.isFinite(model.limit?.context) || !Number.isFinite(model.limit?.output))
      throw new Error(`${role}: model needs tools, context >=8192 and output >=2048`);
    next.lanes[lane] = choice.modelID;
    next.laneProviders[lane] = choice.providerID;
    const reasoning = model.capabilities?.reasoning === true || (Array.isArray(model.variants) && model.variants.some((variant) =>
      variant.settings?.reasoningEffort !== undefined || variant.settings?.thinking !== undefined ||
      variant.body?.reasoning_effort !== undefined || variant.body?.thinking !== undefined));
    lanes[lane] = { priceClass: band === "free" ? "free" : "premium", toolCall: true, contextTokens: model.limit.context,
      outputTokens: model.limit.output,
      capabilities: [...(reasoning ? ["advanced_reasoning"] : []), ...(acceptsImageInput(model) ? ["vision"] : [])] };
    // A paid direct model always carries its band: the column (band key) of roleRoutes is authoritative.
    if (band !== "free") lanes[lane].band = band;
  };
  // generation.roleRoutes entries given as a model (not a lane name) become dispatchable lanes named by directLaneName.
  // free = ordered list; a paid column is one route or { default, heavy? } (heavy gets its own lane).
  for (const [role, bands] of Object.entries(generation.roleRoutes ?? {})) {
    for (const [band, entry] of Object.entries(bands ?? {})) {
      if (band === "free") {
        (Array.isArray(entry) ? entry : []).forEach((route, i) => {
          if (route && route.lane === undefined && route.providerID !== undefined) register(role, band, route, band, directLaneName(role, band, "default", i));
        });
        continue;
      }
      const tiers = isTieredRoute(entry) ? entry : { default: entry };
      for (const [tier, route] of Object.entries(tiers)) {
        if (!route || route.lane !== undefined || route.providerID === undefined) continue;
        register(role, band, route, band, directLaneName(role, band, tier));
      }
    }
  }
  // P8-7: variant IDs the catalog lists for each lane's model (direct and gateway lanes alike); a lane whose
  // model is not in the catalog has none, so a gateway route variant is never applied blindly.
  const modelVariants = {};
  const lanePrices = {};
  for (const [lane, modelID] of Object.entries(next.lanes)) {
    const providerID = next.laneProviders[lane] ?? next.providerId;
    const model = models.find((item) => item.id === modelID && (providerID === undefined || item.providerID === undefined || item.providerID === providerID));
    if (!model) continue;
    const price = catalogPrices(model);
    if (price) lanePrices[lane] = price;
    modelVariants[lane] = Array.isArray(model.variants)
      ? model.variants.map((item) => (typeof item === "string" ? item : item?.id)).filter((id) => typeof id === "string")
      : Object.keys(model.variants ?? {});
  }
  return { config: { ...config, generation: next }, directCapabilities: lanes, modelVariants, lanePrices };
}
