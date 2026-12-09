import test from "node:test";
import assert from "node:assert/strict";
import { add, subtract, average } from "./util.js";

test("add", () => assert.equal(add(2, 3), 5));
test("subtract", () => assert.equal(subtract(5, 3), 2));
test("average", () => assert.equal(average([2, 4, 6]), 4));
