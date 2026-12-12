import { Ledger } from "./ledger.ts";
import { Gateway } from "./gateway_client.ts";
import { run } from "./worker.ts";

const usage = "Usage: node cli.ts submit ORDER ACCOUNT CENTS | get ORDER | cancel ORDER | refund ORDER | run";
try {
  const [command, ...args] = process.argv.slice(2);
  const [id, account, cents] = args;
  const ledgerDir = process.env.LEDGER_DIR;
  const gatewayUrl = process.env.PAYMENT_GATEWAY_URL;
  if (!ledgerDir) throw new Error("Set LEDGER_DIR to the shared ledger directory");
  const arity = new Map([["run", 0], ["submit", 3], ["get", 1], ["cancel", 1], ["refund", 1]]);
  if (arity.get(command) !== args.length || (args.length > 0 && !id?.trim())) throw new Error(usage);
  const amount = Number(cents);
  if (command === "submit" && (!account?.trim() || !/^[0-9]+$/.test(cents) || !Number.isSafeInteger(amount) || amount <= 0)) {
    throw new Error("Supply an account and a positive integer amount in cents");
  }
  const ledger = new Ledger(ledgerDir);
  try {
    if (command === "run") {
      if (!gatewayUrl) throw new Error("Set PAYMENT_GATEWAY_URL to the acquirer URL");
      await run(ledger, new Gateway(gatewayUrl));
    } else {
      const receipt = command === "submit" ? ledger.submit(id, account, amount) :
        command === "cancel" ? ledger.cancel(id) : command === "refund" ? ledger.refund(id) : ledger.get(id);
      console.log(JSON.stringify(receipt));
    }
  } finally {
    ledger.close();
  }
} catch (error) {
  console.error(error instanceof Error ? error.message : String(error));
  process.exitCode = 1;
}
