import { createServer } from "node:http";
import { parseArgs } from "node:util";
import { Acquirer } from "./acquirer.ts";
import { Ledger } from "./db.ts";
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
const acquirer = new Acquirer(values["acquirer-url"]);
createServer((req, res) => {
  void route(req, res, ledger, acquirer).catch(() => {
    res.writeHead(400, { "content-type": "application/json" });
    res.end(JSON.stringify({ error: "Bad request" }));
  });
}).listen(port, "127.0.0.1");
