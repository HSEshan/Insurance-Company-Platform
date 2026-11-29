import type { User, UserRole } from "../types";

export function makeUser(overrides: Partial<User> = {}): User {
  return {
    id: "00000000-0000-4000-8000-000000000001",
    email: "pat@insureco.com",
    first_name: "Pat",
    last_name: "Lee",
    role: "customer" satisfies UserRole,
    is_active: true,
    must_reset_password: false,
    created_at: "2026-01-01T00:00:00Z",
    ...overrides,
  };
}
