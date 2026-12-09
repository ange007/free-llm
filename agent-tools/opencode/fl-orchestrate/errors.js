// Child-session error classification (SPIKE P1-1). Pure, dependency-free.
// Input: the `info.error` object of an assistant message ({ name, data }), same shape in the
// V1 SDK (dist/gen/types.gen.d.ts) and V2 (dist/v2/gen/types.gen.d.ts). Only fields that exist in
// those types are read: name, data.message, data.statusCode, data.isRetryable, data.responseBody,
// data.responseHeaders (keys only), data.metadata values.
export const ERROR_CLASSES = Object.freeze(["aborted", "auth", "unavailable", "context_overflow", "output_limit", "technical"]);

const UNAVAILABLE_STATUS = new Set([429, 503, 529]);
const AUTH_STATUS = new Set([401, 403]);
const UNAVAILABLE_TEXT = /rate[-_\s]?limit|too[_\s]?many[_\s]?requests|quota|insufficient[-_\s]?balance|usage limit|overloaded|resource[_\s]?exhausted/i;
const CONTEXT_TEXT = /context[_\s]?length[_\s]?exceeded|maximum context length|context window|contextwindowexceeded|prompt is too long|exceeds the context|context size/i;

function text(value) {
  return typeof value === "string" ? value : "";
}

function wording(data) {
  const meta = data.metadata && typeof data.metadata === "object" ? Object.values(data.metadata).map(text) : [];
  return [text(data.message), text(data.responseBody), ...meta].join("\n");
}

// Keep the known rejection actionable without copying a provider response or prompt into the journal.
export function childErrorDetail(error) {
  const label = [error?.name, error?.type].find((value) => /^[a-z][a-z0-9_.-]{0,63}$/i.test(text(value))) ?? "Error";
  const status = error?.data?.statusCode ?? error?.status;
  const modelTurnRejected = status === 400 && [error?.message, error?.data?.message, error?.data?.responseBody, error?.response?.body]
    .some((value) => /requests ending with a model turn are not supported/i.test(text(value)));
  return modelTurnRejected ? "child error: provider HTTP 400 rejected a request ending in a model turn" : `child error: ${label}`;
}

export function classifyChildError(error) {
  if (!error || typeof error !== "object") return "technical";
  const name = text(error.name);
  const data = error.data && typeof error.data === "object" ? error.data : {};
  if (name === "MessageAbortedError") return "aborted";
  if (name === "ProviderAuthError") return "auth";
  if (name === "ContextOverflowError") return "context_overflow";
  if (name === "MessageOutputLengthError") return "output_limit";
  const status = Number.isInteger(data.statusCode) ? data.statusCode : undefined;
  if (status !== undefined && AUTH_STATUS.has(status)) return "auth";
  const words = wording(data);
  if ((status !== undefined && UNAVAILABLE_STATUS.has(status)) || UNAVAILABLE_TEXT.test(words)) return "unavailable";
  if (CONTEXT_TEXT.test(words)) return "context_overflow";
  return "technical";
}

// OpenCode retries a throttled request inside the session and reports it as session status { type: "retry", attempt, message, next }.
// True when that message (or the action's text) reads as a rate limit / quota / overload, which is unavailability, not a transient
// fault. A 503 counts only with overload / unavailable wording (a bare 503 is an ordinary server fault); context-caching, context-length
// and output-length limits are not throttles (unless the text carries 429 / 529). Any other retry reason (network drop, a 5xx
// without a throttle word) stays with OpenCode's own retry.
const RETRY_THROTTLE_STATUS = /\b(429|529)\b/;
const RETRY_NOT_A_THROTTLE = /context[-_\s]?(caching|cache|length|window)|(output|completion)[-_\s]?(token[-_\s]?)?(limit|length)|max(imum)?[-_\s]?output/i;
export function isRateLimitRetry(status) {
  if (!status || typeof status !== "object") return false;
  const words = [text(status.message), text(status.action?.reason), text(status.action?.message)].join("\n");
  if (RETRY_THROTTLE_STATUS.test(words)) return true;
  if (RETRY_NOT_A_THROTTLE.test(words)) return false;
  if (/\b503\b/.test(words) && /overload|unavailable/i.test(words)) return true;
  return UNAVAILABLE_TEXT.test(words);
}
