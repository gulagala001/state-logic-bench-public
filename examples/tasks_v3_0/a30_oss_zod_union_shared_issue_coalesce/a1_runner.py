"""Observe public Zod v4 results with Node 24 in the current checkout."""

import subprocess
import sys


PROBE = r"""
import assert from 'node:assert/strict';
import { isDeepStrictEqual } from 'node:util';
import * as z from './packages/zod/src/v4/index.ts';

// Describe the ordered outer issues, the widths of union option lists, and
// how many additional invalid_union records occur inside those lists.
const pathLabel = path => path.length
  ? path.map(part => String(part).replaceAll('.', '_DOT_').toUpperCase()).join('_') : 'ROOT';
const issueLabel = { invalid_type: 'TYPE', invalid_value: 'VALUE', custom: 'CUSTOM', too_small: 'MIN' };
function diagnosis(result, branchView = false) {
  if (result.success) return 'OK';
  const nestedCount = issue => issue.code === 'invalid_union'
    ? 1 + issue.errors.flat().reduce((n, child) => n + nestedCount(child), 0) : 0;
  const issues = result.error.issues;
  const parts = issues.map(issue => {
    const path = pathLabel(issue.path);
    if (issue.code === 'invalid_union') {
      if (issue.inclusive === false) return `X_${path}_${issue.matches.join('x')}`;
      if (branchView) {
        const arms = issue.errors.map(list => list.map(leaf => {
          assert.ok(Object.hasOwn(issueLabel, leaf.code), `unexpected leaf: ${leaf.code}`);
          const type = leaf.code === 'invalid_type' ? `_${leaf.expected.toUpperCase()}` : '';
          return `${issueLabel[leaf.code]}${type}_${pathLabel(leaf.path)}`;
        }).join('_AND_'));
        return `U_${path}__${arms.join('__OR__')}`;
      }
      return `U_${path}_${issue.errors.map(list => list.length).join('x')}`;
    }
    assert.ok(Object.hasOwn(issueLabel, issue.code), `unknown issue code: ${issue.code}`);
    return `${issueLabel[issue.code]}_${path}`;
  });
  const inner = issues.reduce((n, i) => n + nestedCount(i) - Number(i.code === 'invalid_union'), 0);
  if (inner) parts.push(`INNER_${inner}`);
  return parts.join('__');
}

const outcomes = {};
const row = kind => z.object({
  kind: z.literal(kind),
  meta: z.object({ count: z.number(), note: z.string() }),
});
const manifest = z.object({ rows: z.array(z.union([row('a'), row('b'), row('c')])) });
outcomes.manifest_rows = diagnosis(manifest.safeParse({ rows: [
  { kind: 'c', meta: { count: 1, note: 'ok' } },
  { kind: 'other', meta: { count: false, note: null } },
] }));

const route = (kind, message) => z.object({
  kind: z.literal(kind), rate: z.number({ error: message }), stamp: z.string(),
});
const routes = z.union([route('air', 'not numeric'), route('sea', 'not numeric'), route('rail', 'missing rate')]);
outcomes.rate_labels = diagnosis(routes.safeParse({ kind: 'road', rate: false, stamp: 0 }));

const quote = kind => z.object({ kind: z.literal(kind), cost: z.number() });
outcomes.priced_delivery = diagnosis(z.union([quote('bulk'), quote('rush')]).safeParse({ kind: 'rush', cost: 'TBD' }));

const named = z.object({ 'part.no': z.number({ error: 'not numeric' }) });
const nested = z.object({ part: z.object({ no: z.number({ error: 'not numeric' }) }) });
outcomes.part_numbers = diagnosis(z.union([named, nested]).safeParse({ 'part.no': false, part: { no: false } }), true);

const quantity = z.union([
  z.object({ units: z.number().min(1, { error: 'out of range' }) }),
  z.object({ units: z.number().refine(n => n > 0, { error: 'out of range' }) }),
]);
outcomes.quantity_checks = diagnosis(quantity.safeParse({ units: 0 }), true);

const label = type => z.object({ value: type({ error: 'wrong type' }) });
outcomes.typed_values = diagnosis(z.union([label(z.string), label(z.string), label(z.number)]).safeParse({ value: false }), true);

const branch = tag => z.object({ tag: z.literal(tag), get next() { return Chain.optional(); } });
const Chain = z.union([branch('file'), branch('folder')]);
outcomes.directory_chain = diagnosis(Chain.safeParse({ tag: '?', next: { tag: '?', next: { tag: '?' } } }));

const exclusive = z.xor([quote('bulk'), quote('rush')]);
outcomes.exclusive_delivery = diagnosis(exclusive.safeParse({ kind: 'other', cost: 'TBD' }));
const caps = z.xor([z.object({ read: z.boolean() }), z.object({ write: z.boolean() })]);
outcomes.capability_flags = diagnosis(caps.safeParse({ read: true, write: true }));

const checked = z.union([z.object({ id: z.string().min(4) }), z.object({ id: z.number(), active: z.literal(true) })]);
outcomes.identifier_length = diagnosis(checked.safeParse({ id: 'x' }));

const lookup = z.union([
  z.object({ code: z.string().refine(async () => false, { message: 'unknown' }) }),
  z.object({ code: z.string().transform(async s => s.toUpperCase()) }),
]);
const normalized = await lookup.safeParseAsync({ code: 'cg', extra: true });
outcomes.async_lookup = !normalized.success ? diagnosis(normalized)
  : isDeepStrictEqual(normalized.data, { code: 'CG' }) ? 'OK_NORMALIZED' : 'OK_OTHER';

const Link = z.object({ id: z.number(), get next() { return Link.optional(); } });
const numbered = z.object({ kind: z.literal('numbered'), start: Link });
const plain = z.object({ kind: z.literal('plain'), start: Link });
const cycle = id => { const node = { id }; node.next = node; return node; };
const loop = z.union([numbered, plain]).safeParse({ kind: 'plain', start: cycle(2) });
outcomes.linked_route = !loop.success ? diagnosis(loop)
  : loop.data.kind === 'plain' && loop.data.start.id === 2 && loop.data.start.next === loop.data.start
    ? 'OK_CYCLE' : 'OK_OTHER';

const recovered = z.union([plain, z.object({ kind: z.literal('plain'), start: Link.catch({ id: 0 }) })])
  .safeParse({ kind: 'plain', start: cycle('x') });
outcomes.link_default = !recovered.success ? diagnosis(recovered)
  : isDeepStrictEqual(recovered.data, { kind: 'plain', start: { id: 0 } }) ? 'OK_FALLBACK' : 'OK_OTHER';

console.log(JSON.stringify(outcomes));
"""


def main() -> None:
    result = subprocess.run(
        ["node", "--experimental-transform-types", "--import=./slb-tests/resolve-zod-source.mjs",
         "--input-type=module", "-"],
        input=PROBE, capture_output=True, text=True, timeout=10,
    )
    if result.returncode:
        sys.stderr.write(result.stderr)
        raise SystemExit(result.returncode)
    sys.stdout.write(result.stdout)


if __name__ == "__main__":
    main()
