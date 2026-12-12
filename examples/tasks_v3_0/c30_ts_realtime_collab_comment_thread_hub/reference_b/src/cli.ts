import { parseArgs } from "node:util";
import { serve } from "./http.ts";
import { DeliveryPool } from "./delivery_pool.ts";
import { Journal } from "./journal.ts";

const { values } = parseArgs({ options: {
  port: { type: "string" }, "data-dir": { type: "string" }, "notifier-url": { type: "string" },
} });
const port = Number(values.port);
if (!Number.isInteger(port) || port < 1 || port > 65535 || !values["data-dir"] || !values["notifier-url"]) {
  throw new Error("usage: node src/cli.ts --port PORT --data-dir DIR --notifier-url URL");
}
const store = new Journal(values["data-dir"]);
const dispatcher = new DeliveryPool(store, values["notifier-url"]);
serve(port, store, () => dispatcher.pump());
dispatcher.pump();
