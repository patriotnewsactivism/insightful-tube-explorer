/** Backend worker base URL. Override with VITE_WORKER_URL in Vercel / local .env. */
export const WORKER_URL =
  import.meta.env.VITE_WORKER_URL || "https://api.tubescribe.donmatthews.live";
