import { QueryClient } from "@tanstack/react-query";
import { useAuthStore } from "../stores/authStore";

export const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      retry: 1,
      refetchOnWindowFocus: false,
      staleTime: 30_000,
    },
  },
});

// Query keys don't name the user, so drop everything cached for one account
// before another (or nobody) is signed in on this tab.
useAuthStore.subscribe((state, previous) => {
  if (state.user?.id !== previous.user?.id) queryClient.clear();
});
