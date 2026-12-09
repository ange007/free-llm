// fl-orchestrate tests: child-session error classification (offline, unit-level).
import { ERROR_CLASSES, classifyChildError } from "../errors.js";

let failed = 0;
function ok(cond, name) {
  if (cond) console.log(`ok - ${name}`);
  else {
    failed++;
    console.error(`FAIL - ${name}`);
  }
}

const api = (data) => ({ name: "APIError", data: { message: "x", isRetryable: false, ...data } });

ok(Object.isFrozen(ERROR_CLASSES) && ERROR_CLASSES.length === 6, "ERROR_CLASSES is a frozen list of six");
// aborted (V1 and V2 share the shape)
ok(classifyChildError({ name: "MessageAbortedError", data: { message: "aborted" } }) === "aborted", "MessageAbortedError -> aborted");
// auth
ok(classifyChildError({ name: "ProviderAuthError", data: { providerID: "p", message: "bad key" } }) === "auth", "ProviderAuthError -> auth");
ok(classifyChildError(api({ statusCode: 401 })) === "auth", "APIError 401 -> auth");
ok(classifyChildError(api({ statusCode: 403 })) === "auth", "APIError 403 -> auth");
// unavailable
ok(classifyChildError(api({ statusCode: 429, isRetryable: true, responseHeaders: { "retry-after": "5" } })) === "unavailable", "APIError 429 -> unavailable");
ok(classifyChildError(api({ statusCode: 503, isRetryable: true })) === "unavailable", "APIError 503 -> unavailable");
ok(classifyChildError(api({ statusCode: 529 })) === "unavailable", "APIError 529 -> unavailable");
ok(classifyChildError(api({ message: "You exceeded your current QUOTA" })) === "unavailable", "quota wording -> unavailable");
ok(classifyChildError(api({ statusCode: 400, responseBody: '{"error":{"code":"rate_limit_exceeded"}}' })) === "unavailable", "rate-limit body -> unavailable");
// context overflow: V2 dedicated error, V1 only by wording
ok(classifyChildError({ name: "ContextOverflowError", data: { message: "too long", responseBody: "{}" } }) === "context_overflow", "V2 ContextOverflowError -> context_overflow");
ok(classifyChildError(api({ statusCode: 400, message: "This model's Maximum Context Length is 8192 tokens" })) === "context_overflow", "V1 APIError wording -> context_overflow");
ok(classifyChildError(api({ statusCode: 400, responseBody: '{"code":"context_length_exceeded"}' })) === "context_overflow", "context_length_exceeded body -> context_overflow");
ok(classifyChildError(api({ statusCode: 400, message: "ContextWindowExceededError: ..." })) === "context_overflow", "ContextWindowExceeded -> context_overflow");
// output limit
ok(classifyChildError({ name: "MessageOutputLengthError", data: {} }) === "output_limit", "MessageOutputLengthError -> output_limit");
// technical
ok(classifyChildError(api({ statusCode: 500, isRetryable: true, message: "internal" })) === "technical", "APIError 500 -> technical");
ok(classifyChildError({ name: "UnknownError", data: { message: "boom", ref: "r1" } }) === "technical", "UnknownError -> technical");
ok(classifyChildError({ name: "StructuredOutputError", data: { message: "bad", retries: 2 } }) === "technical", "StructuredOutputError -> technical");
ok(classifyChildError({ name: "ContentFilterError", data: { message: "blocked" } }) === "technical", "ContentFilterError -> technical");
ok(classifyChildError(undefined) === "technical", "undefined -> technical");
ok(classifyChildError(null) === "technical", "null -> technical");
ok(classifyChildError("oops") === "technical", "string -> technical");
ok(classifyChildError({}) === "technical", "empty object -> technical");

if (failed) process.exit(1);
console.log("all error classification tests passed");
