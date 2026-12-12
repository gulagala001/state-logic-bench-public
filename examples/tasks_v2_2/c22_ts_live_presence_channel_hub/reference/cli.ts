import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { HubError, run } from './presence.ts';
import type { Command } from './presence.ts';
import { readChannel, updateChannel } from './store.ts';
import type { Debug } from './store.ts';

const help = {
  usage: 'node cli.ts --data-dir DIR COMMAND --channel CHANNEL [options]',
  commands: [
    'join --user-id USER --session-id SESSION --ttl-ms MS',
    'heartbeat | leave --user-id USER --session-id SESSION --epoch EPOCH',
    'publish --user-id USER --session-id SESSION --epoch EPOCH --client-msg-id ID (--body TEXT | --body-file PATH)',
    'presence | sweep',
    'resume --after-seq N',
  ],
  options: [
    'Use the epoch returned by join in later commands for that session.',
    'TTL is positive; --now-ms and --after-seq are nonnegative integers. Without --now-ms, use the wall clock.',
    'A body can be empty. Quote text with spaces, or pass a UTF-8 file.',
    'Writes can pause with --debug-pause-ms MS and --debug-phase before_commit (default) or after_commit.',
    'Success is one JSON object on stdout. Errors are JSON on stderr with a nonzero exit.',
  ],
};

const identityFlags = ['--user-id', '--session-id'];
const fenceFlags = [...identityFlags, '--epoch'];
const commandFlags = new Map([
  ['join', [...identityFlags, '--ttl-ms']], ['heartbeat', fenceFlags], ['leave', fenceFlags],
  ['publish', [...fenceFlags, '--client-msg-id', '--body', '--body-file']],
  ['presence', []], ['sweep', []], ['resume', ['--after-seq']],
]);

function bad(message: string): never { throw new HubError('BAD_ARGS', message); }

function parse(argv: string[]) {
  const prefixed = argv[0] === '--data-dir';
  const [kind, ...args] = prefixed ? argv.slice(2) : argv;
  const spec = commandFlags.get(kind);
  if (!spec) bad(`Expected a command. Use --help for usage.`);
  const writing = kind !== 'presence' && kind !== 'resume';
  const allowed = new Set(['--data-dir', '--channel', '--now-ms', ...spec]);
  if (writing) {
    allowed.add('--debug-pause-ms');
    allowed.add('--debug-phase');
  }
  const flags = new Map<string, string>();
  if (prefixed) flags.set('--data-dir', argv[1]);
  for (let i = 0; i < args.length; i += 2) {
    const [flag, value] = [args[i], args[i + 1]];
    if (!allowed.has(flag)) bad(`Unknown option for ${kind}: ${flag}`);
    if (flags.has(flag)) bad(`Duplicate option: ${flag}`);
    if (value === undefined) bad(`Missing value for ${flag}`);
    flags.set(flag, value);
  }
  const text = (flag: string) => flags.get(flag) || bad(`${flag} requires a nonempty value.`);
  function integer(flag: string, min = 0): number {
    const raw = text(flag);
    const value = Number(raw);
    if (!/^\d+$/.test(raw) || !Number.isSafeInteger(value) || value < min) {
      bad(`${flag} must be a ${min ? 'positive' : 'nonnegative'} safe integer.`);
    }
    return value;
  }
  let debug: Debug | undefined;
  if (flags.has('--debug-pause-ms') || flags.has('--debug-phase')) {
    const phase = flags.get('--debug-phase') ?? 'before_commit';
    if (phase !== 'before_commit' && phase !== 'after_commit') bad('Unknown debug phase.');
    debug = { ms: integer('--debug-pause-ms', 1), phase };
  }
  const dir = resolve(text('--data-dir'));
  const channel = text('--channel');
  const now = flags.has('--now-ms') ? integer('--now-ms') : undefined;
  const session = () => ({ user_id: text('--user-id'), session_id: text('--session-id') });
  const fence = () => ({ ...session(), epoch: text('--epoch') });
  let command: Command;
  switch (kind) {
    case 'join': command = { kind, session: session(), ttl: integer('--ttl-ms', 1) }; break;
    case 'heartbeat':
    case 'leave': command = { kind, session: fence() }; break;
    case 'presence':
    case 'sweep': command = { kind }; break;
    case 'resume': command = { kind, cursor: integer('--after-seq') }; break;
    case 'publish': {
      const lease = fence();
      const id = text('--client-msg-id');
      if (flags.has('--body') === flags.has('--body-file')) bad('Supply exactly one of --body or --body-file.');
      let body = flags.get('--body');
      if (body === undefined) {
        const bytes = readFileSync(text('--body-file'));
        try { body = new TextDecoder('utf-8', { fatal: true, ignoreBOM: true }).decode(bytes); }
        catch { bad('--body-file must contain valid UTF-8.'); }
      }
      command = { kind, session: lease, id, body };
      break;
    }
    default: return bad(`Unknown command: ${kind}`);
  }
  return { dir, channel, now, command, debug, writing };
}

function main(argv: string[]) {
  if (argv.length === 1 && argv[0] === '--help') return help;
  const helpArgs = argv[0] === '--data-dir' ? argv.slice(2) : argv;
  if (helpArgs.length === 1 && helpArgs[0] === '--help') return help;
  if (helpArgs.length === 2 && commandFlags.has(helpArgs[0]) && helpArgs[1] === '--help') return help;
  const { dir, channel, now, command, debug, writing } = parse(argv);
  const result = writing
    ? updateChannel(dir, channel, room => run(room, command, now ?? Date.now()), debug)
    : run(readChannel(dir, channel), command, now ?? Date.now());
  return { channel, ...result };
}

try {
  console.log(JSON.stringify(main(process.argv.slice(2))));
} catch (error) {
  const code = error instanceof HubError ? error.code : 'IO_ERROR';
  console.error(JSON.stringify({ error: code, message: error instanceof Error ? error.message : String(error) }));
  process.exitCode = 1;
}
