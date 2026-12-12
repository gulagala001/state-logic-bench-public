import { createServer } from "node:http";
import { parseArgs } from "node:util";
import { Acquirer } from "./acquirer.ts";
import { Ledger } from "./db.ts";
import { Payments } from "./payments.ts";
import { route } from "./routes.ts";

const { values } = parseArgs({ options: {
  port: { type: "string" },
  "data-dir": { type: "string" },
  "acquirer-url": { type: "string" },
} });
const port = Number(values.port);
if (!Number.isInteger(port) || port < 1 || port > 65535 || !values["data-dir"] || !values["acquirer-url"]) {
  throw new Error("Set --port, --data-dir and --acquirer-url");
}
const ledger = new Ledger(values["data-dir"]);
const payments = new Payments(ledger, new Acquirer(values["acquirer-url"]));
createServer((req, res) => {
  void route(req, res, ledger, payments);
}).listen(port, "127.0.0.1", () => {
  void payments.recoverAtStartup().catch(error => console.error("Startup reconciliation failed", error));
});
