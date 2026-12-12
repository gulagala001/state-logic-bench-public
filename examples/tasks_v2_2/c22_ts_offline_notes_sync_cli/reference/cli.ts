import { createReadStream, mkdirSync } from 'node:fs';
import { posix } from 'node:path';
import { pipeline } from 'node:stream/promises';
import { withVaults } from './lock.ts';
import { importFile, importText, initVault, loadVault, mutateNote, openBlob, publishVault, visibleNotes } from './store.ts';
import { syncVaults } from './sync.ts';

function options(args: string[], allowed: string[]): Map<string, string> {
  const result = new Map<string, string>();
  for (let i = 0; i < args.length; i += 2) {
    const flag = args[i];
    if (!allowed.includes(flag)) throw new Error(`unexpected argument: ${flag}`);
    if (i + 1 === args.length) throw new Error(`missing value for ${flag}`);
    if (result.has(flag)) throw new Error(`duplicate option: ${flag}`);
    result.set(flag, args[i + 1]);
  }
  return result;
}

function required(args: Map<string, string>, flag: string): string {
  const value = args.get(flag);
  if (!value) throw new Error(`${flag} requires a nonempty value`);
  return value;
}

function notePath(value: string): string {
  const path = posix.normalize(value);
  if (posix.isAbsolute(path) || path === '.' || path === '..' ||
      path.startsWith('../') || path.endsWith('/') || /[\r\n\0]/.test(value)) {
    throw new Error(`expected a relative note path: ${JSON.stringify(value)}`);
  }
  return path;
}

async function main(): Promise<void> {
  const [vaultFlag, dir, command, ...args] = process.argv.slice(2);
  if (vaultFlag !== '--vault' || !dir || !command) {
    throw new Error('usage: node cli.ts --vault DIR init|list|write|read|delete|sync');
  }
  switch (command) {
    case 'init':
      options(args, []);
      mkdirSync(dir, { recursive: true });
      withVaults([dir], ([vault]) => initVault(vault));
      return;
    case 'list': {
      options(args, []);
      const paths = withVaults([dir], ([vault]) => [...visibleNotes(loadVault(vault)).keys()]);
      if (paths.length) process.stdout.write(paths.join('\n') + '\n');
      return;
    }
    case 'read': {
      const path = notePath(required(options(args, ['--note']), '--note'));
      const fd = withVaults([dir], ([vault]) => {
        const note = visibleNotes(loadVault(vault)).get(path);
        if (!note) throw new Error(`note not found: ${path}`);
        // Open the immutable blob while locked; the descriptor remains valid
        // even if a writer unlinks the old version as we stream it out.
        return openBlob(vault, note.drafts[0]);
      });
      await pipeline(createReadStream('', { fd }), process.stdout, { end: false });
      return;
    }
    case 'write': {
      const flags = options(args, ['--note', '--content', '--file']);
      const path = notePath(required(flags, '--note'));
      const content = flags.get('--content');
      const file = flags.get('--file');
      if ((content === undefined) === (file === undefined)) {
        throw new Error('write requires exactly one of --content or --file');
      }
      if (file !== undefined) required(flags, '--file');
      withVaults([dir], ([vaultDir]) => {
        const vault = loadVault(vaultDir);
        const blob = file === undefined ? importText(vaultDir, content!) : importFile(vaultDir, file);
        mutateNote(vault, path, blob);
        publishVault(vaultDir, vault);
      });
      return;
    }
    case 'delete': {
      const path = notePath(required(options(args, ['--note']), '--note'));
      withVaults([dir], ([vaultDir]) => {
        const vault = loadVault(vaultDir);
        if (mutateNote(vault, path, null)) publishVault(vaultDir, vault);
      });
      return;
    }
    case 'sync':
      syncVaults(dir, required(options(args, ['--peer']), '--peer'));
      return;
    default:
      throw new Error(`unknown command: ${command}`);
  }
}

main().catch((error: unknown) => {
  console.error(error instanceof Error ? error.message : String(error));
  process.exitCode = 1;
});
