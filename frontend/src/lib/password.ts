// bcrypt only uses the first 72 bytes of a password and the API rejects longer
// ones, so count UTF-8 bytes rather than characters.
export const PASSWORD_MAX_BYTES = 72;
export const PASSWORD_TOO_LONG_MESSAGE =
  "Password must be at most 72 bytes; non-English characters count as more than one.";

export function fitsPasswordByteLimit(value: string): boolean {
  return new TextEncoder().encode(value).length <= PASSWORD_MAX_BYTES;
}
