"""Run public Zod v4 API probes in the current base or patched workspace."""

from pathlib import Path
import subprocess
import sys


# The upstream .ts modules import the emitted .js names. Resolve those to
# source at runtime, without transpiling out of tree or changing the checkout.
PROBE = r"""
import { registerHooks } from 'node:module';
import { pathToFileURL } from 'node:url';
import { resolve } from 'node:path';
const source = pathToFileURL(resolve('packages/zod/src') + '/');
registerHooks({
  resolve(specifier, context, nextResolve) {
    try {
      return nextResolve(specifier, context);
    } catch (error) {
      if (error.code !== 'ERR_MODULE_NOT_FOUND' || !context.parentURL?.startsWith(source.href) ||
          !/^\.\.?\//.test(specifier) || !specifier.endsWith('.js')) throw error;
      const candidate = new URL(specifier.slice(0, -3) + '.ts', context.parentURL);
      if (!candidate.href.startsWith(source.href)) throw error;
      return nextResolve(candidate.href, context);
    }
  },
});
const z = await import(new URL('v4/index.ts', source));

const Node = z.object({ id: z.number(), get next() { return Node.optional(); } });
function pair(id = 'bad') {
  const x = { id };
  const y = { id: 2, next: x };
  x.next = y;
  return { x, y };
}
function observe(result, onSuccess, onFailure) {
  if (result.success) return onSuccess(result.data);
  return onFailure(result.error.issues.map(issue => issue.path.join('.')));
}
const accept = () => 'ACCEPT';
const reject = () => 'REJECT';
const exact = (...expected) => paths => {
  if (JSON.stringify(paths) !== JSON.stringify(expected)) {
    throw new Error(`Unexpected issue paths: ${JSON.stringify(paths)}`);
  }
  return 'REJECT_AT_EXPECTED_PATHS';
};
const outcomes = {};
const catchThenY = z.object({ x: Node.catch({ id: 0 }), y: Node });
outcomes.caught_field_failure = observe(catchThenY.safeParse(pair()), accept, exact('y.next.id'));

const choice = z.union([z.object({ x: Node }), z.object({ y: Node })]);
outcomes.narrow_union_option = observe(choice.safeParse(pair()), accept, reject);

const Checked = z.object({ id: z.unknown(), get next() { return Checked.optional(); } })
  .refine(async node => {
    await Promise.resolve();
    return typeof node.id === 'number';
  });
let release;
const caught = new Promise(resolve => { release = resolve; });
const asyncCatchThenY = z.object({
  x: Checked.catch(() => { release(); return { id: 0 }; }),
  y: z.preprocess(async value => { await caught; return value; }, Checked),
});
outcomes.caught_async_check_failure = observe(await asyncCatchThenY.safeParseAsync(pair()), accept, exact('y.next'));

const Wrapped = z.object({ id: z.number(), next: z.preprocess(x => x, z.lazy(() => Wrapped)) });
const { x, y } = pair();
const mid = { id: 3, next: y };
x.next = mid;
const wrappedChoice = z.union([z.object({ x: Wrapped }), z.object({ y: Wrapped })]);
outcomes.wrapped_three_node_cycle = observe(await wrappedChoice.safeParseAsync({ x, y }), accept, reject);

outcomes.valid_cycle_reused = observe(catchThenY.safeParse(pair(1)), ({ x, y }) => {
  if (x.next !== y || y.next !== x) throw new Error('lost shared cycle');
  return 'ACCEPT_WITH_SHARED_CYCLE';
}, reject);

outcomes.fallback_only = observe(Node.catch({ id: 0 }).safeParse(pair().x), value => {
  if (value.id !== 0 || value.next !== undefined) throw new Error('wrong fallback output');
  return 'ACCEPT_FALLBACK';
}, reject);

const Direct = z.object({ left: Node, right: Node });
const bad = { id: 'bad' };
outcomes.shared_field_failure = observe(Direct.safeParse({ left: bad, right: bad }), accept,
  exact('left.id', 'right.id'));

const Slow = z.object({
  id: z.number().refine(async id => { await Promise.resolve(); return id > 0; }),
  get next() { return Slow.optional(); },
});
const Concurrent = z.object({ left: Slow, right: Slow });
const shared = { id: -1 };
outcomes.concurrent_field_failure = observe(await Concurrent.safeParseAsync({ left: shared, right: shared }),
  accept, exact('left.id', 'right.id'));

console.log(JSON.stringify(outcomes));
"""


def main() -> None:
    result = subprocess.run(
        ["node", "--experimental-transform-types", "--input-type=module", "-e", PROBE],
        cwd=Path.cwd(), capture_output=True, text=True, timeout=10,
    )
    if result.returncode:
        sys.stderr.write(result.stderr)
        raise SystemExit(result.returncode)
    sys.stdout.write(result.stdout)


if __name__ == "__main__":
    main()
