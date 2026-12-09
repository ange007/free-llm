import { Rpc } from "@opencode/plugin/rpc";

const anyObject = { type: "object", additionalProperties: true };
const escalationInput = {
  type: "object",
  properties: { runId: { type: "string" }, stageId: { type: "string" }, nonce: { type: "string" } },
  required: ["runId", "stageId", "nonce"],
  additionalProperties: false,
};
export const SettingsRpc = Rpc.define({
  id: "fl-orchestrate.settings",
  methods: {
    get: { input: { type: "object", additionalProperties: false }, output: anyObject },
    save: {
      input: { type: "object", properties: { profile: anyObject }, required: ["profile"], additionalProperties: false },
      output: anyObject,
    },
    runs: { input: { type: "object", additionalProperties: false }, output: anyObject },
    cancel: { input: { type: "object", properties: { runId: { type: "string" } }, required: ["runId"], additionalProperties: false }, output: anyObject },
    recover: { input: { type: "object", properties: { runId: { type: "string" } }, required: ["runId"], additionalProperties: false }, output: anyObject },
    problems: { input: { type: "object", additionalProperties: false }, output: anyObject },
    cleanup: { input: { type: "object", additionalProperties: false }, output: anyObject },
    approveEscalation: { input: escalationInput, output: anyObject },
    denyEscalation: { input: escalationInput, output: anyObject },
  },
  events: {},
});

// OpenCode (2.4+) checks each RPC answer against its JSON schema and refuses the whole answer for one undefined field
// or a non-finite number. Each handler's answer goes out as what JSON carries: undefined fields dropped, undefined
// array items and NaN/Infinity as null.
export function jsonAnswers(handlers) {
  return Object.fromEntries(Object.entries(handlers).map(([name, handler]) => [name, async (...args) => {
    const answer = await handler(...args);
    return answer === undefined ? null : JSON.parse(JSON.stringify(answer));
  }]));
}
