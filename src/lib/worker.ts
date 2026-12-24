import { supabase } from "@/integrations/supabase/client";

/** Backend worker base URL. Override with VITE_WORKER_URL in Vercel / local .env. */
export const WORKER_URL =
  import.meta.env.VITE_WORKER_URL || "https://api.tubescribe.donmatthews.live";

/** Authorization header for worker routes that require a signed-in user. */
export async function workerAuthHeaders(): Promise<Record<string, string>> {
  const { data } = await supabase.auth.getSession();
  const token = data.session?.access_token;
  return token ? { Authorization: `Bearer ${token}` } : {};
}

/** POST JSON to the worker and parse a JSON response, including CORS/network failures. */
export async function workerPostJson<T = Record<string, unknown>>(
  path: string,
  body: unknown,
): Promise<T> {
  const authHeaders = await workerAuthHeaders();
  const res = await fetch(`${WORKER_URL}${path}`, {
    method: "POST",
    headers: { "Content-Type": "application/json", ...authHeaders },
    body: JSON.stringify(body),
  });
  const raw = await res.text();
  let data: { error?: string } & Record<string, unknown> = {};
  try {
    data = raw ? JSON.parse(raw) : {};
  } catch {
    throw new Error(
      res.ok ? "Worker returned a non-JSON response" : `Request failed (${res.status})`,
    );
  }
  if (res.status === 401) {
    throw new Error(data.error || "Sign in to continue.");
  }
  if (!res.ok) {
    throw new Error(data.error || `Request failed (${res.status})`);
  }
  return data as T;
}
