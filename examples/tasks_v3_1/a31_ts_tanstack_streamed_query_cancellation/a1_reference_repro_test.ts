import assert from 'node:assert/strict';
import { test } from 'node:test';
import { setImmediate as drain } from 'node:timers/promises';
import { QueryClient, experimental_streamedQuery as stream, isCancelledError }
  from '../packages/query-core/src/index.ts';

test('repro_cancelled_updates', async () => {
  const client = new QueryClient();
  const queryKey = ['inbox'];
  const ready = Promise.withResolvers<void>();
  const release = Promise.withResolvers<void>();
  const running = client.query({
    queryKey,
    queryFn: stream({async *streamFn() {
      ready.resolve();
      await release.promise;
      yield 'yesterday';
    }}),
  });
  const cancelled = assert.rejects(running, isCancelledError);
  await ready.promise;
  await client.cancelQueries({queryKey});
  await cancelled;
  await client.query({queryKey, queryFn: () => ['today']});
  release.resolve();
  await drain();
  assert.deepEqual(client.getQueryData(queryKey), ['today']);
});
