// Optional, user-private settings shared by the cross-platform Desktop GUI.
// Model credentials and Assessment tokens never belong in this file.

import { mkdirSync, readFileSync, renameSync, unlinkSync, writeFileSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, join } from "node:path";
import { PROFILE_GENERATION_KEYS, normalizeLegacyConfig } from "./contracts.js";

const PROFILE_NAME = "fl-orchestrate-settings.json";
const PROFILE_KEYS = new Set(["schemaVersion", "policy", "writePaths", "testCommands", "lintCommands", "language", "questions", "generation", "limits"]);
const GENERATION_KEYS = new Set(PROFILE_GENERATION_KEYS);

export function settingsProfilePath(home = homedir()) {
  return join(home, ".config", "opencode", PROFILE_NAME);
}

// Legacy keys of removed settings (policy, limits.maxPremiumCheckpoints) are still accepted in a stored profile and
// migrated by normalizeLegacyConfig; the result never carries them.
export function mergeSettingsProfile(base, profile) {
  return normalizeLegacyConfig(mergeSettingsProfileRaw(base, profile));
}

function mergeSettingsProfileRaw(base, profile) {
  if (!profile) return base;
  if (!profile || typeof profile !== "object" || Array.isArray(profile)) throw new Error("settings profile must be an object");
  for (const key of Object.keys(profile)) {
    if (!PROFILE_KEYS.has(key)) throw new Error(`settings profile has unsupported property "${key}"`);
  }
  if (profile.schemaVersion !== 1) throw new Error("settings profile schemaVersion must be 1");
  if (profile.generation !== undefined) {
    if (!profile.generation || typeof profile.generation !== "object" || Array.isArray(profile.generation))
      throw new Error("settings profile generation must be an object");
    for (const key of Object.keys(profile.generation)) {
      if (!GENERATION_KEYS.has(key)) throw new Error(`settings profile generation has unsupported property "${key}"`);
    }
  }
  const generation = profile.generation === undefined ? base?.generation : {
    ...(base?.generation ?? {}), ...profile.generation,
  };
  for (const key of ["roleLanes", "paidRoleLanes", "providerBands"]) {
    if (!profile.generation?.[key]) continue;
    const roleLanes = { ...(base?.generation?.[key] ?? {}) };
    for (const [role, lane] of Object.entries(profile.generation[key])) {
      if (lane === null) delete roleLanes[role];
      else roleLanes[role] = lane;
    }
    generation[key] = roleLanes;
  }
  if (profile.generation?.roleRoutes) {
    // Merged per role, then per band; null deletes a role entry or one band route.
    const roleRoutes = { ...(base?.generation?.roleRoutes ?? {}) };
    for (const [role, bands] of Object.entries(profile.generation.roleRoutes)) {
      if (bands === null) { delete roleRoutes[role]; continue; }
      const merged = { ...(roleRoutes[role] ?? {}) };
      if (bands && typeof bands === "object" && !Array.isArray(bands)) {
        for (const [band, route] of Object.entries(bands)) {
          if (route === null) delete merged[band];
          else merged[band] = route;
        }
        roleRoutes[role] = merged;
      } else roleRoutes[role] = bands;
    }
    generation.roleRoutes = roleRoutes;
  }
  return {
    ...base,
    ...profile,
    generation,
    limits: profile.limits === undefined ? base?.limits : { ...(base?.limits ?? {}), ...profile.limits },
  };
}

export function readSettingsProfile(file = settingsProfilePath()) {
  let raw;
  try {
    raw = readFileSync(file, "utf8");
  } catch (error) {
    if (error?.code === "ENOENT") return null;
    throw new Error("could not read the local settings profile");
  }
  try {
    return JSON.parse(raw);
  } catch {
    throw new Error("local settings profile is not valid JSON");
  }
}

export function writeSettingsProfile(profile, file = settingsProfilePath()) {
  // Validate the exact persisted shape before writing; credentials are not part
  // of the allowlisted profile contract.
  mergeSettingsProfile({}, profile);
  mkdirSync(dirname(file), { recursive: true });
  const temporary = `${file}.${process.pid}.${Date.now()}.tmp`;
  try {
    writeFileSync(temporary, `${JSON.stringify(profile, null, 2)}\n`, { encoding: "utf8", mode: 0o600, flag: "wx" });
    renameSync(temporary, file);
  } catch (error) {
    try { unlinkSync(temporary); } catch {}
    throw new Error(`could not save local settings profile: ${String(error?.message ?? error).slice(0, 160)}`);
  }
  return profile;
}
