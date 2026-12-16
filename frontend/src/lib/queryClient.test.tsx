import { QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen } from "@testing-library/react";
import { delay, http } from "msw";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it } from "vitest";
import { ProfilePage } from "../features/profile/ProfilePage";
import { useAuthStore } from "../stores/authStore";
import { makeUser } from "../test/fixtures";
import { ok } from "../test/page";
import { API, server } from "../test/server";
import { queryClient } from "./queryClient";

const signIn = (id: string) =>
  act(() => useAuthStore.getState().setAuth(makeUser({ id }), `access-${id}`, `refresh-${id}`));

function openProfile() {
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter>
        <ProfilePage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

afterEach(() => queryClient.clear());

describe("query cache across accounts", () => {
  it.each([["after signing out", true], ["when the session is replaced", false]] as const)(
    "never shows the previous user's data %s",
    async (_, signOut) => {
      server.use(http.get(`${API}/customers/me`, () => ok({ date_of_birth: "1970-02-03" })));
      signIn("first");
      const first = openProfile();
      await screen.findByText("1970-02-03");
      first.unmount();

      if (signOut) act(() => useAuthStore.getState().clearAuth());
      signIn("second");
      server.use(
        http.get(`${API}/customers/me`, async () => {
          await delay(20);
          return ok({ date_of_birth: "1999-12-31" });
        }),
      );
      openProfile();

      expect(screen.queryByText("1970-02-03")).toBeNull();
      expect(await screen.findByText("1999-12-31")).toBeVisible();
    },
  );

  it("keeps the cache when the same user's tokens or details change", () => {
    signIn("first");
    queryClient.setQueryData(["policies"], "cached");
    act(() => {
      useAuthStore.getState().setTokens("access-2", "refresh-2");
      useAuthStore.getState().setUser(makeUser({ id: "first", phone: "555-0100" }));
    });
    expect(queryClient.getQueryData(["policies"])).toBe("cached");
  });
});
