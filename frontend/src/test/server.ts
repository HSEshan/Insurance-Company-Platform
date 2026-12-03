import { setupServer } from "msw/node";

/** Shared MSW server; tests add per-case handlers with `server.use(...)`. */
export const server = setupServer();

/** Same default as `lib/api.ts` when `VITE_API_URL` is unset. */
export const API = "http://localhost:8000/api/v1";
