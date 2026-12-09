// OpenCode's select uses option values in a quoted data-key CSS selector.
export function modelChoiceKey(providerID, modelID) {
  return encodeURIComponent(JSON.stringify([providerID, modelID]));
}

export function parseModelChoiceKey(key) {
  return JSON.parse(decodeURIComponent(key));
}
