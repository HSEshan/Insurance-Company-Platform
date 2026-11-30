import { describe, expect, it } from "vitest";
import { fitsPasswordByteLimit } from "./password";

describe("fitsPasswordByteLimit", () => {
  it("counts UTF-8 bytes, not characters", () => {
    expect(fitsPasswordByteLimit("é".repeat(36))).toBe(true); // 72 bytes
    expect(fitsPasswordByteLimit("é".repeat(36) + "a")).toBe(false); // 73 bytes
    expect(fitsPasswordByteLimit("a".repeat(72))).toBe(true);
    expect(fitsPasswordByteLimit("a".repeat(73))).toBe(false);
  });
});
