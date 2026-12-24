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
