import { readFileSync } from 'node:fs';
import { posix } from 'node:path';
import { initVault, loadVault, saveVault } from './store.ts';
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

function main(): void {
  const [vaultFlag, dir, command, ...args] = process.argv.slice(2);
  if (vaultFlag !== '--vault' || !dir || !command) {
    throw new Error('usage: node cli.ts --vault DIR init|list|write|read|delete|sync');
  }
  switch (command) {
    case 'init':
      options(args, []);
      initVault(dir);
      return;
    case 'list': {
      options(args, []);
      const paths = [...loadVault(dir).notes]
        .filter(([, note]) => note.text !== null)
        .map(([path]) => path);
      if (paths.length) process.stdout.write(paths.join('\n') + '\n');
      return;
    }
    case 'sync':
      syncVaults(dir, required(options(args, ['--peer']), '--peer'));
      return;
    case 'write':
    case 'read':
    case 'delete': {
      const flags = options(args, command === 'write' ? ['--note', '--content', '--file'] : ['--note']);
      const path = notePath(required(flags, '--note'));
      const vault = loadVault(dir);
      if (command === 'read') {
        const note = vault.notes.get(path);
        if (!note || note.text === null) throw new Error(`note not found: ${path}`);
        process.stdout.write(note.text);
        return;
      }
      let text: string | null = null;
      if (command === 'write') {
        const content = flags.get('--content');
        const file = flags.get('--file');
        if (content !== undefined && file === undefined) {
          text = content;
        } else if (file !== undefined && content === undefined) {
          text = readFileSync(file, 'utf8');
        } else {
          throw new Error('write requires exactly one of --content or --file');
        }
      }
      vault.notes.set(path, { text, updatedAt: Date.now(), deviceId: vault.deviceId });
      saveVault(dir, vault);
      return;
    }
    default:
      throw new Error(`unknown command: ${command}`);
  }
}

try {
  main();
} catch (error) {
  console.error(error instanceof Error ? error.message : String(error));
  process.exitCode = 1;
}
