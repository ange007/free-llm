import test from "node:test";
import assert from "node:assert/strict";
import { add, clamp } from "./index.js";

test("add", () => assert.equal(add(1, 2), 3));
test("clamp", () => assert.equal(clamp(9, 0, 5), 5));
