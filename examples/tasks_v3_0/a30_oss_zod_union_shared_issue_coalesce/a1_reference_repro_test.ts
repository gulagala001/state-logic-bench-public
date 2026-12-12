import assert from 'node:assert/strict';
import { test } from 'node:test';
import * as z from '../packages/zod/src/v4/index.ts';

test('repro_shared_union_issue_coalescing', () => {
  const shipment = z.union([
    z.object({ depot: z.string(), pickupDay: z.number() }),
    z.object({ depot: z.string(), street: z.string() }),
  ]);
  const result = shipment.safeParse({ depot: null, pickupDay: false, street: 17 });
  assert.equal(result.success, false);

  const issues = result.error.issues;
  const common = issues.filter(i => i.code === 'invalid_type');
  assert.deepEqual(common.map(i => i.path), [['depot']], 'show the common depot error once');
  const choice = issues.find(i => i.code === 'invalid_union');
  assert.ok(choice, 'both delivery methods also have their own error');
  assert.equal(issues.length, 2);
  assert.deepEqual(choice.errors.map(option => option.map(i => [i.code, i.path])), [
    [['invalid_type', ['pickupDay']]],
    [['invalid_type', ['street']]],
  ]);
});
