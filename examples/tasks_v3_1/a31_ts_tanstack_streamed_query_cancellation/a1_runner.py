"""Observe public Query Core APIs on a materialized tree; no transport or real-time deadlines."""

import subprocess
import sys


PROBE = r"""
import { QueryClient, QueryObserver, isCancelledError, experimental_streamedQuery as stream }
  from './packages/query-core/src/index.ts';
import { setImmediate as drain } from 'node:timers/promises';

const queryKey = ['updates'];
async function observe({seed, mode, consume, operation, page, delayed, copied, buffer}) {
  const client = new QueryClient();
  if (seed) client.setQueryData(queryKey, ['seed']);
  let opens = 0;
  const ready = Promise.withResolvers();
  const gate = Promise.withResolvers();
  const queryFn = stream({
    refetchMode: mode,
    async *streamFn(context) {
      opens++;
      if (consume) void context.signal;
      if (buffer) yield 'first';
      ready.resolve();
      await gate.promise;
      yield 'late';
    },
  });
  const options = {
    queryKey,
    queryFn: delayed ? async context => {
      ready.resolve();
      await gate.promise;
      return queryFn(context);
    } : queryFn,
    ...(copied ? {persister: (fn, context) => fn({...context})} : {}),
  };
  let stop;
  if (operation === 'leave') {
    stop = new QueryObserver(client, options).subscribe(() => {});
  } else {
    const fetch = page
      ? client.infiniteQuery({...options, initialPageParam: 0, getNextPageParam: () => undefined})
      : client.query(options);
    fetch.catch(error => { if (!isCancelledError(error)) throw error; });
  }
  await ready.promise;
  if (operation === 'leave') stop();
  if (operation === 'remove') client.removeQueries({queryKey});
  if (operation === 'cancel' || operation === 'replace') await client.cancelQueries({queryKey});
  if (operation === 'replace') await client.query({queryKey, queryFn: () => ['fresh']});
  gate.resolve();
  await drain(); // drain the finite promise chain without guessing a sleep interval
  const data = client.getQueryData(queryKey);
  const result = data === undefined ? 'NONE' : data.map(x => x.toUpperCase()).join('_');
  const status = client.getQueryState(queryKey)?.fetchStatus ?? 'absent';
  client.clear();
  return [opens ? 'OPEN' : 'CLOSED', result, status.toUpperCase()].join('__');
}

const schedules = {
  current: {seed: true, mode: 'append', buffer: true},
  withdraw: {seed: true, mode: 'append', buffer: true, operation: 'cancel'},
  cooperative: {seed: true, mode: 'append', buffer: true, operation: 'cancel', consume: true},
  detach: {operation: 'leave', buffer: true},
  detach_aware: {operation: 'leave', buffer: true, consume: true},
  refresh: {seed: true, mode: 'replace', operation: 'replace', buffer: true},
  next_route: {operation: 'replace'},
  evict: {operation: 'remove'},
  first_page: {operation: 'cancel', page: true},
  deferred: {operation: 'replace', delayed: true},
  persisted: {operation: 'replace', copied: true},
  intact: {seed: true, mode: 'replace', buffer: true},
};
const outcomes = {};
for (const [id, options] of Object.entries(schedules)) outcomes[id] = await observe(options);
console.log(JSON.stringify(outcomes));
"""


if __name__ == "__main__":
    result = subprocess.run(
        ["node", "--experimental-transform-types", "--import=./slb-tests/resolve-source.mjs",
         "--input-type=module", "-"],
        input=PROBE, capture_output=True, text=True, timeout=10,
    )
    if result.returncode:
        sys.stderr.write(result.stderr)
        raise SystemExit(result.returncode)
    sys.stdout.write(result.stdout)
