import axios, {
  AxiosError,
  type AxiosRequestConfig,
  type InternalAxiosRequestConfig,
} from "axios";
import { useAuthStore } from "../stores/authStore";
import type { ApiErrorDetail, Envelope, TokenPair } from "../types";

const baseURL =
  import.meta.env.VITE_API_URL ?? "http://localhost:8000/api/v1";

export const api = axios.create({ baseURL });

/** OpenAPI UI lives at /api/docs, next to (not under) the /api/v1 JSON prefix. */
export function apiDocsHref(path = "/api/docs"): string {
  if (/^https?:\/\//i.test(baseURL)) {
    return new URL(path, baseURL).href;
  }
  return path;
}

api.interceptors.request.use((config: InternalAxiosRequestConfig) => {
  const token = useAuthStore.getState().accessToken;
  if (token) {
    config.headers.Authorization = `Bearer ${token}`;
  }
  return config;
});

// Single-flight refresh so concurrent 401s don't trigger multiple refreshes.
let refreshPromise: Promise<string | null> | null = null;

async function refreshAccessToken(): Promise<string | null> {
  const { refreshToken, setTokens, clearAuth } = useAuthStore.getState();
  if (!refreshToken) {
    clearAuth();
    return null;
  }
  try {
    const res = await axios.post<Envelope<TokenPair>>(
      `${baseURL}/auth/refresh`,
      { refresh_token: refreshToken },
    );
    const tokens = res.data.data;
    if (!tokens) {
      clearAuth();
      return null;
    }
    setTokens(tokens.access_token, tokens.refresh_token);
    return tokens.access_token;
  } catch {
    clearAuth();
    return null;
  }
}

api.interceptors.response.use(
  (response) => response,
  async (error: AxiosError) => {
    const original = error.config as
      | (AxiosRequestConfig & { _retry?: boolean })
      | undefined;

    if (error.response?.status === 401 && original && !original._retry) {
      original._retry = true;
      refreshPromise = refreshPromise ?? refreshAccessToken();
      const newToken = await refreshPromise;
      refreshPromise = null;
      if (newToken) {
        original.headers = {
          ...original.headers,
          Authorization: `Bearer ${newToken}`,
        };
        return api(original);
      }
    }
    await readBlobError(error);
    return Promise.reject(error);
  },
);

/**
 * File downloads ask for a Blob, so a refusal's JSON envelope arrives as one
 * too. Parse it, or `getErrorMessage` can't see the server's message.
 */
async function readBlobError({ response }: AxiosError): Promise<void> {
  if (!(response?.data instanceof Blob) || !response.data.type.includes("json")) return;
  try {
    response.data = JSON.parse(await response.data.text());
  } catch {
    // Not valid JSON after all; callers fall back to the generic message.
  }
}

/**
 * End the session on the server. Sends the refresh token so the server can
 * revoke it too (sessions from before server-side logout are revoked by token).
 * Callers should clear local auth state whether or not this succeeds.
 */
export async function logoutSession(): Promise<void> {
  const { refreshToken } = useAuthStore.getState();
  await api.post("/auth/logout", refreshToken ? { refresh_token: refreshToken } : {});
}

/** Extract a human-readable message from an Axios error envelope. */
export function getErrorMessage(error: unknown, fallback = "Something went wrong."): string {
  if (error instanceof AxiosError) {
    const detail = (error.response?.data as Envelope<unknown> | undefined)?.error as
      | ApiErrorDetail
      | undefined;
    if (error.response?.status === 422 && detail?.message === "Request validation failed.") {
      const errors = detail.details?.errors;
      const messages = new Map<string, string>();
      if (Array.isArray(errors)) {
        for (const issue of errors) {
          // Validation entries also contain the submitted input.
          const field = Array.isArray(issue?.loc) && issue.loc.length > 1 && issue.loc.at(-1);
          if (typeof field !== "string" || !field || typeof issue.msg !== "string" || !issue.msg) continue;
          if (messages.has(field)) continue;
          const label = field[0].toUpperCase() + field.slice(1).replace(/_/g, " ");
          messages.set(field, label + ": " + issue.msg);
          if (messages.size === 3) break;
        }
      }
      if (messages.size) return [...messages.values()].join("; ");
    }
    if (detail?.message) {
      return detail.message;
    }
    if (error.message) {
      return error.message;
    }
  }
  return fallback;
}

export async function listAll<T>(path: string, filters: Record<string, string> = {}) {
  const items: T[] = [];
  for (let page = 1; ; page++) {
    const { data } = await api.get<Envelope<T[]>>(path, {
      params: { ...filters, page, per_page: 100 },
    });
    if (!data.data?.length) break;
    items.push(...data.data);
    if (!data.meta || items.length >= data.meta.total) break;
  }
  return items;
}
