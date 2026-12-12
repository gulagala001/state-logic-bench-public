import { parseArgs } from "node:util";
import { serve } from "./http.ts";
import { Notifier } from "./notifier.ts";
import { Store } from "./store.ts";

const { values } = parseArgs({ options: {
  port: { type: "string" }, "data-dir": { type: "string" }, "notifier-url": { type: "string" },
} });
const port = Number(values.port);
if (!Number.isInteger(port) || port < 1 || port > 65535 || !values["data-dir"] || !values["notifier-url"]) {
  throw new Error("usage: node src/cli.ts --port PORT --data-dir DIR --notifier-url URL");
}
const notifier = new Notifier(values["notifier-url"]);
const store = new Store(values["data-dir"], notifier);
serve(port, store, () => {});
