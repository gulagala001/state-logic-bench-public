import type { Event } from "./protocol.ts";

// Each document has its own stream. A retry with the same Idempotency-Key
// and event returns the same receipt even if the original response was lost.
export async function publish(url: string, doc: string, event: Event): Promise<boolean> {
  const key = `${encodeURIComponent(doc)}/${event.version}`;
  try {
    const response = await fetch(`${url.replace(/\/$/, "")}/documents/${encodeURIComponent(doc)}/events`, {
      method: "POST",
      headers: { "Content-Type": "application/json", "Idempotency-Key": key },
      body: JSON.stringify(event),
      signal: AbortSignal.timeout(2200),
    });
    if (!response.ok) {
      await response.body?.cancel();
      return false;
    }
    const receipt = await response.json();
    return receipt.version === event.version;
  } catch {
    return false;
  }
}
