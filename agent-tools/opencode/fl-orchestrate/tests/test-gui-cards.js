import { laneCardView, slimLaneCard, weakestBasis } from "../gui-cards.js";

let failures = 0;
function ok(value, name) {
  if (value) console.log(`ok - ${name}`);
  else { failures++; console.log(`FAIL - ${name}`); }
}
const floor = { contextTokens: 8192, outputTokens: 2048 };
const full = {
  priceClass: "free", band: "free", variantOf: "code", toolCall: true, contextTokens: 131072, headContextTokens: 262144,
  outputTokens: 8192, limitsComplete: true, capabilities: ["advanced_reasoning", "vision"], families: ["a", "b", "c", "d"],
  basis: { toolCall: "measured", contextTokens: "declared", vision: "unknown" }, checkedAt: "2026-11-18T09:55:00+00:00",
};

{
  const v = laneCardView("code-free", full, { floor, reasons: [] });
  ok(v.band === "free" && v.context === 131072 && v.headContext === 262144 && v.output === 8192, "full card: band and limits");
  ok(v.tools && v.reasoning && v.vision, "full card: tools, reasoning and vision badges");
  ok(v.families.length === 3 && v.basis === "unknown" && v.variantOf === "code" && v.checkedAt.startsWith("2026"), "full card: 3 families, weakest basis, variantOf, checkedAt");
  ok(v.reasons.length === 0, "full card is usable");
}
{
  const v = laneCardView("old", { priceClass: "premium", toolCall: true, contextTokens: 16000, outputTokens: 4096 }, { floor });
  ok(v.band === "priced" && v.reasons.length === 0, "old card with priceClass only maps to a band");
  ok(v.headContext === "—" && v.basis === "—" && v.variantOf === "—" && v.checkedAt === "—" && !v.vision && !v.reasoning, "old card: missing fields are dashes");
}
ok(laneCardView("m", { ...full, band: "mixed", priceClass: "mixed" }, { floor }).reasons.includes("band_mixed"), "mixed band reason");
ok(laneCardView("u", { ...full, band: "unknown" }, { floor }).reasons.includes("band_unknown"), "unknown band reason");
ok(laneCardView("n", { toolCall: true, contextTokens: 9000, outputTokens: 3000, priceClass: "mixed" }, { floor }).reasons.includes("band_unknown"), "unrecognised priceClass without band is unknown");
{
  const v = laneCardView("l", { ...full, limitsComplete: false, contextTokens: 0 }, { floor });
  ok(v.reasons.includes("limits_incomplete") && v.reasons.includes("context_insufficient") && v.context === "—", "limits incomplete and below floor");
}
{
  const v = laneCardView("d", full, { floor, reasons: ["access_denied"] });
  ok(v.reasons.join() === "access_denied", "key has no access");
  ok(laneCardView("x", full, { floor, reasons: ["access_unverified"] }).reasons.includes("access_unverified"), "access unverified");
}
{
  const v = laneCardView("e", undefined, undefined);
  ok(v.band === "—" && v.reasons.includes("band_unknown") && v.reasons.includes("tools_unverified"), "no card does not crash");
  ok(laneCardView("e", { capabilities: "bad", families: 5, basis: 7 }, null).families.length === 0, "malformed optional fields do not crash");
}
ok(weakestBasis({ a: "measured", b: "declared", c: "bogus" }) === "declared" && weakestBasis(null) === null, "weakestBasis");
{
  const slim = slimLaneCard({ ...full, deploymentCount: 6, capabilities: ["x", "vision"], basis: { a: "measured", b: "inherited" } }, "free");
  ok(slim.basis === "inherited" && slim.deploymentCount === undefined && slim.capabilities.join() === "vision" && slim.families.length === 3, "slim card is small");
  ok(laneCardView("s", slim, { floor }).basis === "inherited", "view accepts a slim card");
}
if (failures) process.exit(1);
