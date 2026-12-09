// Route normalization: one pure function turns the ONE route table per role (generation.roleRoutes) into ordered
// candidates per role and band; the runner reads only this result. See docs/orchestration/02-plugin.md section 2.

import { ALLOWED, isTieredRoute, laneBand, laneMatchesBand } from "./contracts.js";
import { directLaneName, migrateLegacyRoutes } from "./route-migration.js";

/**
 * @typedef {{ lane: string, source: string, variant?: string }} Route  lane = dispatchable key, source = producing config key
 */

function push(list, seen, lane, source, variant) {
  if (typeof lane !== "string" || !lane || seen.has(lane)) return;
  seen.add(lane);
  list.push(typeof variant === "string" && variant ? { lane, source, variant } : { lane, source });
}

/**
 * Pure. Reads roleRoutes only: free = ordered list, included/priced = one route or { default, heavy? }.
 * (A paidRoleLanes left by the config loader is migrated here, because only here the lane cards are known.)
 * roleAlternates are kept apart as same-band technical fallbacks (see stageCandidates).
 *
 * @param {object} config validated plugin config (direct models are lanes named by directLaneName)
 * @param {{ cards?: Record<string, object> }} [deps] cards: lane name -> capability card
 * @returns {Record<string, { free: Route[], included: Route[], priced: Route[], alternates: Route[], tiers: object }>}
 */
export function normalizeRoutes(config, { cards = {} } = {}) {
  let g = config?.generation ?? {};
  if (g.paidRoleLanes && typeof g.paidRoleLanes === "object") {
    g = migrateLegacyRoutes(g, { bandOf: (lane) => (cards && Object.hasOwn(cards, lane) ? laneBand(cards[lane]) : null) }).generation;
  }
  const roles = new Set([...Object.keys(g.roleRoutes ?? {}), ...Object.keys(g.roleAlternates ?? {})]);
  const out = {};
  for (const role of [...roles].sort()) {
    const entry = { free: [], included: [], priced: [], alternates: [], tiers: {} };
    const seen = new Set();
    const stored = g.roleRoutes?.[role];
    const freeList = Array.isArray(stored?.free) ? stored.free : [];
    freeList.forEach((route, i) => {
      if (route && typeof route === "object") push(entry.free, seen, typeof route.lane === "string" ? route.lane : directLaneName(role, "free", "default", i), "roleRoutes", route.variant);
    });
    for (const band of ALLOWED.bands) {
      if (band === "free") continue;
      const route = stored?.[band];
      if (!route || typeof route !== "object") continue;
      // A tiered route { default, heavy? }: default is the band's route; heavy is kept apart in entry.tiers[band] and
      // ordered by stageCandidates according to the stage's difficulty.
      const tiered = isTieredRoute(route);
      const base = tiered ? route.default : route;
      if (base && typeof base === "object") {
        push(entry[band], seen, typeof base.lane === "string" ? base.lane : directLaneName(role, band), "roleRoutes", base.variant);
      }
      if (tiered && route.heavy && typeof route.heavy === "object") {
        const lane = typeof route.heavy.lane === "string" ? route.heavy.lane : directLaneName(role, band, "heavy");
        const variant = typeof route.heavy.variant === "string" && route.heavy.variant ? route.heavy.variant : undefined;
        (entry.tiers[band] ??= {}).heavy = { lane, source: "roleRoutes:heavy", ...(variant ? { variant } : {}) };
      }
    }
    // roleAlternates: applied within whatever band the caller asks for (same price class as today)
    const altSeen = new Set();
    for (const lane of Array.isArray(g.roleAlternates?.[role]) ? g.roleAlternates[role] : []) push(entry.alternates, altSeen, lane, "roleAlternates");
    out[role] = entry;
  }
  return out;
}

/**
 * Tier used to pick a paid route: "heavy" or "normal". The core's stage.difficulty is the only input (heavy -> heavy;
 * light, normal or missing -> normal).
 */
export function tierDifficulty(stage) {
  return stage?.difficulty === "heavy" ? "heavy" : "normal";
}

/**
 * Ordered, de-duplicated candidates for one stage in one band. `band` is free | included | priced, or the
 * legacy "premium" = included followed by priced.
 *
 * Order: the band's configured routes (free: the list in order; paid: that band's entry, heavy tier first for a heavy
 * stage), then the stage's recommended_lane (only when the role has no configured route in the band, free and legacy
 * "premium"), then roleAlternates.
 *
 * Free band: every base lane whose card is not free and whose `<lane>-free` card exists is replaced by the
 * variant (source gets a `+free_variant` suffix); an already-free base is kept and its variant may follow.
 * Paid bands are never translated.
 *
 * @returns {Route[]}
 */
export function stageCandidates(routes, stage, band, cards = {}) {
  const entry = routes?.[stage?.role];
  const list = [];
  const seen = new Set();
  const hasCard = (name) => Boolean(cards) && Object.hasOwn(cards, name);
  const add = (route) => {
    if (band === "free" && typeof route.lane === "string" && route.lane && !route.lane.endsWith("-free")) {
      const variant = `${route.lane}-free`;
      if (hasCard(variant)) {
        if (hasCard(route.lane) && laneBand(cards[route.lane]) === "free") push(list, seen, route.lane, route.source, route.variant);
        push(list, seen, variant, `${route.source}+free_variant`, route.variant);
        return;
      }
    }
    push(list, seen, route.lane, route.source, route.variant);
  };
  // Tiered paid routes: per band a heavy stage tries heavy first, then default; any other stage default first, then heavy
  // as a same-band alternate (a technical failure falls back inside the band).
  const heavy = tierDifficulty(stage) === "heavy";
  const ofBand = (b) => {
    const t = entry?.tiers?.[b]?.heavy;
    if (!t) return entry?.[b] ?? [];
    return heavy ? [t, ...(entry[b] ?? [])] : [...(entry[b] ?? []), t];
  };
  const configured = !entry ? [] : band === "premium" ? [...ofBand("included"), ...ofBand("priced")] : ofBand(band);
  configured.forEach(add);
  const rec = stage?.recommended_lane;
  if (!configured.length && typeof rec === "string" && rec && (band === "free" || band === "premium")) {
    add({ lane: rec, source: "recommended_lane" });
  }
  (entry?.alternates ?? []).forEach(add);
  return list;
}

/**
 * Capability-driven lane search [P2-7]. Pure. Candidate lane names for one band, from snapshot cards only:
 * the lane must be one the plugin already knows as accessible (`isAccessible(name)`), never a public
 * `<account>:<model>` name or a `-fbN` fallback step, and its card must belong to the SAME band (never crosses
 * bands). Order: for the free band `-free` variants first, then contextTokens descending, then name.
 * The caller still applies the role floor, required capabilities and minimum context.
 *
 * @param {Record<string, object>} cards snapshot lane cards
 * @param {(name: string) => boolean} isAccessible
 * @param {string} band free | included | priced | premium
 * @returns {string[]}
 */
export function searchLanes(cards, isAccessible, band) {
  const names = [];
  for (const name of Object.keys(cards ?? {})) {
    if (!isAccessible(name) || name.includes(":") || /-fb\d+$/i.test(name)) continue;
    if (!laneMatchesBand(cards[name], band)) continue;
    names.push(name);
  }
  const context = (name) => (Number.isFinite(cards[name].contextTokens) ? cards[name].contextTokens : -1);
  const preferred = (name) => (band === "free" && name.endsWith("-free") ? 0 : 1);
  return names.sort((a, b) => preferred(a) - preferred(b) || context(b) - context(a) || (a < b ? -1 : a > b ? 1 : 0));
}

/**
 * Identity family of a direct OpenCode model [P2-8]: lower-case, no provider prefix, no `:free` / `-free` suffix.
 */
export function normalizeModelFamily(modelID) {
  if (typeof modelID !== "string") return null;
  const id = modelID.trim().toLowerCase().split("/").pop().replace(/:free$/, "").replace(/-free$/, "");
  return id || null;
}
