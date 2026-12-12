export type Op = { op: "put"; block: string; text: string } | { op: "delete"; block: string };
export type Edit = { version: number; kind: "edit"; actor: string; requestId: string; base: number; ops: Op[] };
export type Removal = { version: number; kind: "revoke"; actor: string; member: string };
export type Event = Edit | Removal;
export type Header = { version: 0; kind: "create"; owner: string; editors: string[] };

export class Rejected extends Error {}
export function reject(code = "INVALID"): never { throw new Rejected(code); }

export function id(value: string | undefined): string {
  if (!value || value.length > 128 || /[\u0000-\u001f\u007f]/.test(value)) reject();
  return value;
}

export function version(value: string | undefined): number {
  if (value === undefined || !/^(0|[1-9]\d*)$/.test(value) || !Number.isSafeInteger(Number(value))) reject();
  return Number(value);
}

export function parseOps(raw: string): Op[] {
  let batch: unknown;
  try { batch = JSON.parse(raw); } catch { reject(); }
  if (!Array.isArray(batch) || !batch.length || batch.length > 512) reject();
  return batch.map(item => {
    if (!item || typeof item !== "object" || typeof item.block !== "string") reject();
    const block = id(item.block);
    if (item.op === "put" && typeof item.text === "string" && Object.keys(item).length === 3) {
      return { op: "put", block, text: item.text };
    }
    if (item.op === "delete" && Object.keys(item).length === 2) return { op: "delete", block };
    return reject();
  });
}

export async function body(): Promise<string> {
  process.stdout.write("READY\n");
  let bytes = 0;
  const chunks: Buffer[] = [];
  for await (const chunk of process.stdin) {
    bytes += chunk.length;
    if (bytes > 1024 * 1024) reject();
    chunks.push(chunk);
  }
  return Buffer.concat(chunks).toString("utf8");
}
