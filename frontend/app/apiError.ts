export async function requireOk(response: Response, fallback: string, credits: 1 | 2 = 1) {
  if (response.ok) return;
  const body = await response.json().catch(() => null);
  const detail = body?.detail;
  const message = typeof detail === "string" ? detail : detail?.message;
  if (typeof message !== "string" || !message.trim()) throw new Error(fallback);
  const guidance = /historical or no longer required/i.test(message)
    ? ` Go to Generate and regenerate the current application documents. This costs ${credits} credit${credits === 1 ? "" : "s"}.`
    : "";
  throw new Error(message + guidance);
}
