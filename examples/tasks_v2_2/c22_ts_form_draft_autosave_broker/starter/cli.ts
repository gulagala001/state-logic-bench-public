import { readFileSync } from 'node:fs';
import { autosave, DraftError, newDraft, openTab, submit, view } from './draft.ts';
import { initStore, loadStore, saveStore } from './store.ts';

const usage = [
  'node cli.ts --store DIR init',
  'node cli.ts --store DIR open --doc ID --tab TAB',
  'node cli.ts --store DIR read --doc ID',
  'node cli.ts --store DIR autosave --doc ID --tab TAB --base-version V --save-id ID (--body TEXT | --file PATH)',
  'node cli.ts --store DIR submit --doc ID --tab TAB --base-version V --submit-id ID',
  'node cli.ts --store DIR history --doc ID',
];

const docFlag = ['--doc'];
const tabFlags = [...docFlag, '--tab'];
const mutationFlags = [...tabFlags, '--base-version'];

function invalid(message: string): never {
  throw new DraftError('invalid_usage', message);
}

function options(args: string[], allowed: string[]): Map<string, string> {
  const flags = new Map<string, string>();
  for (let i = 0; i < args.length; i += 2) {
    const flag = args[i];
    if (!allowed.includes(flag)) invalid(`Unexpected option: ${flag}`);
    if (flags.has(flag)) invalid(`Duplicate option: ${flag}`);
    if (i + 1 === args.length) invalid(`Missing value for ${flag}`);
    flags.set(flag, args[i + 1]);
  }
  return flags;
}

function required(flags: Map<string, string>, flag: string): string {
  const value = flags.get(flag);
  if (!value) invalid(`${flag} requires a nonempty value.`);
  return value;
}

function checkMutationArgs(flags: Map<string, string>, idFlag: string): void {
  const base = required(flags, '--base-version');
  if (!/^\d+$/.test(base) || !Number.isSafeInteger(Number(base))) {
    invalid('--base-version must be a nonnegative integer.');
  }
  required(flags, idFlag);
}

function readBody(flags: Map<string, string>): string {
  const body = flags.get('--body');
  const file = flags.has('--file');
  if ((body !== undefined) === file) invalid('Supply exactly one of --body or --file.');
  return body === undefined ? readFileSync(required(flags, '--file'), 'utf8') : body;
}

function main(argv: string[]): unknown {
  const [storeFlag, dir, command, ...args] = argv;
  if ((argv.length === 1 && storeFlag === '--help') ||
      (storeFlag === '--store' && dir && command === '--help' && args.length === 0)) {
    return {
      usage,
      expectations: [
        'Use --tab for mutations; the token from open is not a command argument.',
        'Save or submit against the version the tab last saw.',
        'For stale mutations: nonzero exit and JSON stderr with error: version_conflict and version: the latest version.',
        'Retrying the same request for a document should return its original result, even after subsequent changes.',
        'Reusing a save ID for different work should fail with save_id_conflict.',
        'Reject new edits to a submitted document with submitted.',
      ],
      prototype: 'The prototype parses base versions and request IDs but does not check for stale writes or retries.',
    };
  }
  if (storeFlag !== '--store' || !dir || !command) {
    invalid('Expected --store DIR followed by a command. Use --help for usage.');
  }

  let flags: Map<string, string>;
  switch (command) {
    case 'init':
      options(args, []);
      initStore(dir);
      return { ok: true };
    case 'read':
    case 'history':
      flags = options(args, docFlag);
      break;
    case 'open':
      flags = options(args, tabFlags);
      break;
    case 'autosave':
      flags = options(args, [...mutationFlags, '--save-id', '--body', '--file']);
      checkMutationArgs(flags, '--save-id');
      break;
    case 'submit':
      flags = options(args, [...mutationFlags, '--submit-id']);
      checkMutationArgs(flags, '--submit-id');
      break;
    default:
      invalid(`Unknown command: ${command}. Use --help for usage.`);
  }

  const id = required(flags, '--doc');
  const store = loadStore(dir);
  const existing = store.get(id);
  if (command === 'open') {
    const draft = existing ?? newDraft();
    const { token, created } = openTab(draft, required(flags, '--tab'));
    if (created) {
      store.set(id, draft);
      saveStore(dir, store);
    }
    return { ...view(draft), token };
  }
  if (!existing) throw new DraftError('not_found', `No draft for document ${id}.`);
  if (command === 'read') return view(existing);
  if (command === 'history') return existing.history;

  const tab = required(flags, '--tab');
  const change = command === 'autosave'
    ? autosave(existing, tab, readBody(flags))
    : submit(existing, tab);
  saveStore(dir, store);
  return change;
}

try {
  console.log(JSON.stringify(main(process.argv.slice(2))));
} catch (error) {
  const code = error instanceof DraftError ? error.code : 'store_or_file_error';
  const message = error instanceof Error ? error.message : String(error);
  console.error(JSON.stringify({ error: code, message }));
  process.exitCode = 1;
}
