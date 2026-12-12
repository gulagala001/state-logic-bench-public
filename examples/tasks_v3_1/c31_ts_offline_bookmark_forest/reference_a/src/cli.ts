import { createServer } from 'node:http';
import { parseArgs } from 'node:util';
import { openLibrary } from './library.ts';

const { values } = parseArgs({ options: { port: { type: 'string' }, 'data-dir': { type: 'string' } } });
const library = openLibrary(values['data-dir']!);

createServer(async (req, res) => {
  const send = (code: number, data: unknown) => {
    res.writeHead(code, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify(data));
  };
  try {
    switch (req.method + ' ' + req.url) {
      case 'GET /health': return send(200, { ok: true });
      case 'GET /library': return send(200, { items: library.items() });
      case 'GET /sync': return send(200, { edits: library.edits() });
      case 'POST /sync': {
        req.setEncoding('utf8');
        let input = '';
        for await (const chunk of req) input += chunk;
        const { edits } = JSON.parse(input);
        if (!Array.isArray(edits)) return send(400, { error: 'expected edits' });
        if (!library.receive(edits)) return send(409, { error: 'conflicting edit' });
        return send(200, { ok: true });
      }
      default: return send(404, {});
    }
  } catch (err) {
    if (!res.destroyed) send(err instanceof SyntaxError ? 400 : 500, { error: String(err) });
  }
}).listen(Number(values.port), '127.0.0.1');
