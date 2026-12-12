// create DOC OWNER [EDITOR ...]  |  pull DOC ACTOR [SINCE]  |  run
// push DOC ACTOR REQUEST_ID BASE [OPS_JSON]  (omit OPS_JSON to pipe after READY)
// revoke DOC OWNER MEMBER [--wait-index]
// Success prints a JSON receipt; command rejections print {error} on stderr.
import { Store } from "./store.ts";
import { body, id, parseOps, Rejected, reject, version } from "./protocol.ts";
import { run, waitForIndex } from "./worker.ts";

async function main([cmd, ...args]: string[]): Promise<unknown> {
  const root = process.env.WORKSPACE_DIR;
  if (!root) throw new Error("set WORKSPACE_DIR to the workspace directory");
  const store = new Store(root);
  const url = process.env.AUDIT_URL;
  if (cmd === "run" && !args.length) return run(store, auditUrl(url));
  const doc = id(args[0]);
  if (doc === "." || doc === ".." || encodeURIComponent(doc).length > 230) reject();
  const actor = id(args[1]);
  switch (cmd) {
    case "create":
      return store.create(doc, actor, args.slice(2).map(id));
    case "pull":
      if (args.length > 3) reject();
      return store.pull(doc, actor, version(args[2] ?? "0"));
    case "push": {
      if (args.length !== 4 && args.length !== 5) reject();
      const requestId = id(args[2]);
      const base = version(args[3]);
      if (args.length === 4) await store.preflight(doc, actor);
      const ops = parseOps(args[4] ?? await body());
      return store.push(doc, actor, requestId, base, ops);
    }
    case "revoke": {
      if (args.length !== 3 && !(args.length === 4 && args[3] === "--wait-index")) reject();
      const waitUrl = args[3] ? auditUrl(url) : undefined;
      const receipt = await store.revoke(doc, actor, id(args[2]));
      if (waitUrl) await waitForIndex(store, waitUrl, doc, receipt.version);
      return receipt;
    }
    default:
      return reject();
  }
}

function auditUrl(url?: string): string {
  if (!url) throw new Error("set AUDIT_URL to the audit service base URL");
  return url;
}

try {
  console.log(JSON.stringify(await main(process.argv.slice(2))));
} catch (err) {
  if (err instanceof Rejected) {
    console.error(JSON.stringify({ error: err.message }));
    process.exitCode = 1;
  } else {
    console.error(err);
    process.exitCode = 2;
  }
}
