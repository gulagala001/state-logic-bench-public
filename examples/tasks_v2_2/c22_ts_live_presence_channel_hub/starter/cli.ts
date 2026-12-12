import { readFileSync } from 'node:fs';
import { HubError, join, leave, liveMember, members, memberView, publish, sweep } from './presence.ts';
import { load, save } from './store.ts';
import type { Debug, Phase } from './store.ts';

const usage = [
  'node cli.ts --data-dir DIR COMMAND --channel CHANNEL [options]',
  'join --user-id USER --session-id SESSION --ttl-ms TTL',
  'heartbeat | leave --user-id USER --session-id SESSION --epoch EPOCH',
  'publish --user-id USER --session-id SESSION --epoch EPOCH --client-msg-id ID (--body TEXT | --body-file PATH)',
  'presence | sweep',
  'resume --after-seq CURSOR',
];
const responses = [
  'Each success prints one JSON object including channel.',
  'Keep the latest epoch from join for heartbeat, publish and leave on that session.',
  'join and heartbeat include user_id, session_id, epoch (opaque string), expires_at_ms.',
  'leave includes user_id, session_id, left; presence lists members with the same lease fields as join.',
  'sweep reports removed (count); publish returns seq and client_msg_id.',
  'resume lists events (seq, user_id, session_id, client_msg_id, body), strictly after the cursor.',
  'Errors are JSON on stderr with a nonzero exit: BAD_ARGS, LEASE_INACTIVE, MSG_ID_CONFLICT, or an I/O error.',
];
const options = [
  'TTL must be positive; cursor and --now-ms are nonnegative integers. Time defaults to wall clock.',
  'Mutations accept --debug-pause-ms MS and optional --debug-phase before_commit (default) or after_commit.',
  'A pause prints a stderr JSON line with event=commit_pause and the phase, before any receipt is printed.',
  'before_commit pauses with a write pending but not yet visible; after_commit pauses after saving but before replying.',
];
const identity = ['--user-id', '--session-id'];
const lease = [...identity, '--epoch'];
const specific = new Map([
  ['join', [...identity, '--ttl-ms']], ['heartbeat', lease], ['leave', lease],
  ['publish', [...lease, '--client-msg-id', '--body', '--body-file']],
  ['presence', []], ['sweep', []], ['resume', ['--after-seq']],
]);
const writes = new Set(['join', 'heartbeat', 'leave', 'publish', 'sweep']);

function bad(message: string): never { throw new HubError('BAD_ARGS', message); }

async function main(argv: string[]) {
  if (argv.length === 1 && argv[0] === '--help') return { usage, responses, options };
  const [dataFlag, dir, command, ...args] = argv;
  const flagsForCommand = specific.get(command);
  if (dataFlag !== '--data-dir' || !dir || !flagsForCommand) bad('Use --help for usage.');
  const allowed = ['--channel', '--now-ms', ...flagsForCommand];
  if (writes.has(command)) allowed.push('--debug-pause-ms', '--debug-phase');
  const flags = new Map<string, string>();
  for (let i = 0; i < args.length; i += 2) {
    const [flag, value] = [args[i], args[i + 1]];
    if (!allowed.includes(flag) || flags.has(flag) || value === undefined) bad('Invalid option: ' + flag);
    flags.set(flag, value);
  }
  const text = (key: string) => flags.get(key) || bad('Expected ' + key);
  function number(key: string, min = 0) {
    const raw = text(key), value = Number(raw);
    if (!/^\d+$/.test(raw) || !Number.isSafeInteger(value) || value < min) bad('Invalid ' + key);
    return value;
  }
  let debug: Debug | undefined;
  if (flags.has('--debug-pause-ms') || flags.has('--debug-phase')) {
    const phase = flags.get('--debug-phase') ?? 'before_commit';
    if (phase !== 'before_commit' && phase !== 'after_commit') bad('Invalid --debug-phase');
    debug = { ms: number('--debug-pause-ms', 1), phase: phase as Phase };
  }

  const channel = text('--channel');
  const now = flags.has('--now-ms') ? number('--now-ms') : Date.now();
  const data = load(dir);
  const room = data[channel] ??= { members: [], events: [] };
  if (command === 'presence') return { channel, members: members(room, now) };
  if (command === 'resume') {
    const cursor = number('--after-seq');
    return { channel, events: room.events.filter(event => event.seq > cursor) };
  }
  let result;
  if (command === 'sweep') {
    result = { removed: sweep(room, now) };
  } else {
    const who = { user_id: text('--user-id'), session_id: text('--session-id') };
    if (command === 'join') {
      const ttl = number('--ttl-ms', 1);
      if (!Number.isSafeInteger(now + ttl)) bad('Lease out of range');
      result = memberView(join(room, who, now, ttl));
    } else {
      text('--epoch');
      const member = liveMember(room, who, now);
      if (command === 'heartbeat') {
        member.expires_at_ms = now + member.ttl;
        result = memberView(member);
      } else if (command === 'leave') {
        leave(room, who);
        result = { ...who, left: true };
      } else {
        const id = text('--client-msg-id');
        if (flags.has('--body') === flags.has('--body-file')) bad('Supply --body or --body-file, not both.');
        const body = flags.get('--body') ?? readFileSync(text('--body-file'), 'utf8');
        const event = publish(room, who, id, body);
        result = { seq: event.seq, client_msg_id: event.client_msg_id };
      }
    }
  }
  await save(dir, data, debug);
  return { channel, ...result };
}

try {
  console.log(JSON.stringify(await main(process.argv.slice(2))));
} catch (err) {
  const error = err as Error;
  console.error(JSON.stringify({ error: err instanceof HubError ? err.code : 'IO_ERROR', message: error.message }));
  process.exitCode = 1;
}
