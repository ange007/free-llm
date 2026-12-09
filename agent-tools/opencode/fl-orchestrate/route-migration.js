// One-time migration of the removed routing keys into generation.roleRoutes. Pure and browser-safe (no imports): the
// config loader (contracts.js normalizeLegacyConfig), the route normalization and the Settings page all share it.
//
// Target model: ONE route table per role, roleRoutes[role] = { free: [route, ...], included: route|{default,heavy?},
// priced: route|{default,heavy?} }. A route is { lane, variant? } or { providerID, modelID, variant? }.
//
// Legacy key                    -> where it goes
//   roleLanes[role]             -> appended to roleRoutes[role].free
//   roleModels[role].free       -> first entry of roleRoutes[role].free
//   roleModels[role].premium    -> the paid column given by providerBands[providerID] (default priced)
//   paidRoleLanes[role]         -> the paid column given by the lane's card band (needs bandOf; without it the key
//                                  stays until a caller that knows the cards migrates it; default priced)
//   roleAlternates[role]        -> appended to roleRoutes[role].free when the role has a primary free route (the key
//                                  itself stays: same-band technical fallbacks, also for a role with alternates only)
//   laneVariants / variantByDifficulty -> route.variant on lane routes (+ a heavy variant on paid lane routes)
//   providerBands, coordinatorLane, smallLane, difficultyLanes -> dropped (note)
// A slot (free list, included, priced) that roleRoutes already fills is never overwritten: the explicit entry wins.

export const LEGACY_ROUTE_KEYS = Object.freeze([
  "roleLanes", "paidRoleLanes", "roleModels", "providerBands", "coordinatorLane", "smallLane", "difficultyLanes",
  "laneVariants", "variantByDifficulty",
]);

const isObj = (v) => v !== null && typeof v === "object" && !Array.isArray(v);
const isTiered = (r) => isObj(r) && r.lane === undefined && r.providerID === undefined && r.modelID === undefined &&
  ["default", "heavy", "light"].some((k) => Object.hasOwn(r, k));
const isLaneRoute = (r) => isObj(r) && typeof r.lane === "string" && r.lane !== "";
const isModelRoute = (r) => isObj(r) && typeof r.providerID === "string" && r.providerID !== "" && typeof r.modelID === "string" && r.modelID !== "";
const keyOf = (r) => (isLaneRoute(r) ? `lane:${r.lane}` : isModelRoute(r) ? `model:${r.providerID}/${r.modelID}` : null);
const PAID = ["included", "priced"];

// Lane name of a direct-model route (resolveModelRoutes registers it, normalizeRoutes dispatches it). `index` is the
// position in the free list (0 = first); paid routes: tier "default" | "heavy".
export function directLaneName(role, band, tier = "default", index = 0) {
  if (band === "free") return index === 0 ? `direct-route-free-${role}` : `direct-route-free-${role}-${index + 1}`;
  return tier === "default" ? `direct-route-${band}-${role}` : `direct-route-${band}-${role}-${tier}`;
}

// Human label of a route for reports: "provider/model" for a direct model, the lane name for a gateway lane.
export function routeLabel(route) {
  if (isModelRoute(route)) return `${route.providerID}/${route.modelID}${route.variant ? `#${route.variant}` : ""}`;
  return isLaneRoute(route) ? route.lane : null;
}

/**
 * @param {object} generation raw generation block (never mutated)
 * @param {{ bandOf?: (lane: string) => string|null }} [deps] lane -> its card band; absent = paidRoleLanes stay pending
 * @returns {{ generation: object, notes: Array<[string, string]> }} the same object when nothing is legacy
 */
export function migrateLegacyRoutes(generation, { bandOf = null } = {}) {
  const g = generation;
  if (!isObj(g)) return { generation: g, notes: [] };
  const rr0 = isObj(g.roleRoutes) ? g.roleRoutes : null;
  // A paidRoleLanes without card knowledge stays pending, and so do the variant keys that apply to its lane.
  const pendingPaid = isObj(g.paidRoleLanes) && !bandOf;
  const stays = (k) => pendingPaid && (k === "paidRoleLanes" || k === "laneVariants" || k === "variantByDifficulty");
  const hasLegacyKey = LEGACY_ROUTE_KEYS.some((k) => Object.hasOwn(g, k) && !stays(k));
  const freeNeedsShape = rr0 && Object.values(rr0).some((e) => isObj(e) && e.free !== undefined && e.free !== null && !Array.isArray(e.free));
  if (!hasLegacyKey && !freeNeedsShape) return { generation: g, notes: [] };
  const notes = [];
  const note = (key, text) => notes.push([key, text]);
  const roleRoutes = {};
  for (const [role, entry] of Object.entries(rr0 ?? {})) roleRoutes[role] = isObj(entry) ? { ...entry } : entry;

  // Everything the migration cannot carry over is reported, never dropped silently.
  const dropped = [];
  const droppedLight = (role, route) => { if (route !== undefined && route !== null) dropped.push([`dropped.${role}.light`, `dropped: ${routeLabel(route) ?? "a free light route"} (the free list of ${role} has no light tier; difficulty comes from the Assessment)`]); };

  // 1. an old single/tiered free route becomes the first entries of the free list
  for (const [role, entry] of Object.entries(roleRoutes)) {
    if (!isObj(entry) || entry.free === undefined || entry.free === null || Array.isArray(entry.free)) continue;
    if (isTiered(entry.free)) droppedLight(role, entry.free.light);
    entry.free = isTiered(entry.free) ? [entry.free.default, entry.free.heavy].filter((r) => r !== undefined) : [entry.free];
  }

  const roles = new Set([
    ...Object.keys(isObj(g.roleLanes) ? g.roleLanes : {}), ...Object.keys(isObj(g.roleModels) ? g.roleModels : {}),
    ...Object.keys(isObj(g.paidRoleLanes) && bandOf ? g.paidRoleLanes : {}), ...Object.keys(isObj(g.roleAlternates) ? g.roleAlternates : {}),
  ]);
  const slot = (role) => (isObj(roleRoutes[role]) ? roleRoutes[role] : (roleRoutes[role] ??= {}));
  const migrated = new Set();
  for (const role of [...roles].sort()) {
    if (roleRoutes[role] !== undefined && !isObj(roleRoutes[role])) continue; // malformed: validation reports it
    const existing = isObj(roleRoutes[role]) ? roleRoutes[role] : {};
    const explicitFree = Array.isArray(existing.free);
    const list = [];
    const seen = new Set();
    const add = (route) => {
      if (isTiered(route)) { droppedLight(role, route.light); add(route.default); add(route.heavy); return; }
      const k = keyOf(route);
      if (k && !seen.has(k)) { seen.add(k); list.push({ ...route }); }
    };
    const choices = isObj(g.roleModels) && isObj(g.roleModels[role]) ? g.roleModels[role] : null;
    if (choices?.free) add(choices.free);
    if (isObj(g.roleLanes) && typeof g.roleLanes[role] === "string" && g.roleLanes[role]) add({ lane: g.roleLanes[role] });
    // Alternates follow a primary route; a role that only has alternates keeps them as fallbacks behind the core's
    // recommended lane (as before), so no free list is invented for it.
    const alts = isObj(g.roleAlternates) && Array.isArray(g.roleAlternates[role]) ? g.roleAlternates[role] : [];
    if (list.length) for (const lane of alts) if (typeof lane === "string" && lane) add({ lane });
    if (!explicitFree && list.length) { slot(role).free = list; migrated.add(`${role}.free`); }
    if (choices?.premium && isModelRoute(choices.premium)) {
      const band = isObj(g.providerBands) && PAID.includes(g.providerBands[choices.premium.providerID]) ? g.providerBands[choices.premium.providerID] : "priced";
      if (!isObj(roleRoutes[role]) || roleRoutes[role][band] === undefined || roleRoutes[role][band] === null) { slot(role)[band] = { ...choices.premium }; migrated.add(`${role}.${band}`); }
      else dropped.push([`dropped.${role}.${band}`, `dropped: ${routeLabel(choices.premium)} (column already set: roleRoutes.${role}.${band} stays as written; a paid column is one route, not a list)`]);
    }
    const paidLane = isObj(g.paidRoleLanes) && bandOf ? g.paidRoleLanes[role] : undefined;
    if (typeof paidLane === "string" && paidLane) {
      const b = bandOf(paidLane);
      const band = PAID.includes(b) ? b : "priced";
      if (!isObj(roleRoutes[role]) || roleRoutes[role][band] === undefined || roleRoutes[role][band] === null) { slot(role)[band] = { lane: paidLane }; migrated.add(`${role}.${band}`); }
      else dropped.push([`dropped.${role}.${band}`, `dropped: ${paidLane} (column already set: roleRoutes.${role}.${band} stays as written; a paid column is one route, not a list)`]);
    }
  }

  // 2. variants: route.variant on lane routes; a heavy variant on paid lane routes
  const laneVariants = isObj(g.laneVariants) ? g.laneVariants : {};
  const byDifficulty = isObj(g.variantByDifficulty) ? g.variantByDifficulty : {};
  const withVariant = (route, fallback) => {
    if (!isLaneRoute(route) || route.variant) return route;
    const v = laneVariants[route.lane] ?? fallback;
    return typeof v === "string" && v ? { ...route, variant: v } : route;
  };
  if (!pendingPaid && (Object.keys(laneVariants).length || Object.keys(byDifficulty).length)) {
    for (const entry of Object.values(roleRoutes)) {
      if (!isObj(entry)) continue;
      if (Array.isArray(entry.free)) entry.free = entry.free.map((r) => withVariant(r, byDifficulty.normal));
      for (const band of PAID) {
        const route = entry[band];
        if (!isObj(route)) continue;
        if (isTiered(route)) {
          const next = { ...route };
          if (route.default) next.default = withVariant(route.default, byDifficulty.normal);
          if (route.heavy) next.heavy = withVariant(route.heavy, byDifficulty.heavy);
          entry[band] = next;
        } else {
          const base = withVariant(route, byDifficulty.normal);
          const heavy = isLaneRoute(base) && typeof byDifficulty.heavy === "string" && byDifficulty.heavy && byDifficulty.heavy !== base.variant
            ? { ...base, variant: byDifficulty.heavy } : null;
          entry[band] = heavy ? { default: base, heavy } : base;
        }
      }
    }
  }

  const out = { ...g };
  for (const key of LEGACY_ROUTE_KEYS) if (!stays(key)) delete out[key];
  if (Object.keys(roleRoutes).length || rr0) out.roleRoutes = roleRoutes;

  const present = (k) => Object.hasOwn(g, k) && g[k] !== null && !(isObj(g[k]) && Object.keys(g[k]).length === 0);
  if (present("roleLanes")) note("roleLanes", "roleLanes was migrated into roleRoutes[role].free (the one route table per role)");
  if (present("roleModels")) note("roleModels", "roleModels was migrated into roleRoutes (free -> the free list, premium -> the column of its provider band, default priced)");
  if (present("paidRoleLanes") && bandOf) note("paidRoleLanes", "paidRoleLanes was migrated into roleRoutes (the column follows the lane's card band)");
  if (isObj(g.roleAlternates) && Object.keys(g.roleAlternates).length && [...migrated].some((m) => m.endsWith(".free")))
    note("roleAlternates", "roleAlternates were appended to the free list of roleRoutes; they also stay as same-band technical fallbacks");
  if (present("providerBands")) note("providerBands", "providerBands is ignored: the column (included/priced) of a route is its band");
  if (present("coordinatorLane") || present("smallLane")) note("coordinatorLane", "coordinatorLane/smallLane are no longer used and were dropped");
  if (present("difficultyLanes")) note("difficultyLanes", "difficultyLanes was dropped: the free band uses exactly the free list of roleRoutes; difficulty comes from the Assessment");
  if (!pendingPaid && (present("laneVariants") || present("variantByDifficulty"))) {
    note("variants", "laneVariants/variantByDifficulty were migrated into route.variant (and a heavy variant on paid lane routes); light/free-heavy variants have no route form and were dropped");
  }
  notes.push(...dropped);
  return { generation: out, notes };
}

// Every gateway lane name the route table points at (roleRoutes lane routes, a still pending paidRoleLanes): the
// lanes whose model entries the plugin registers with the host.
export function routeLaneNames(generation) {
  const names = new Set();
  const take = (route) => { if (isLaneRoute(route)) names.add(route.lane); };
  for (const entry of Object.values(isObj(generation?.roleRoutes) ? generation.roleRoutes : {})) {
    if (!isObj(entry)) continue;
    if (Array.isArray(entry.free)) entry.free.forEach(take); else take(entry.free);
    for (const band of PAID) {
      const route = entry[band];
      if (isTiered(route)) { take(route.default); take(route.heavy); } else take(route);
    }
  }
  for (const lane of Object.values(isObj(generation?.paidRoleLanes) ? generation.paidRoleLanes : {})) if (typeof lane === "string" && lane) names.add(lane);
  return [...names];
}
