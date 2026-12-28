"""Runner node's driver, which `run` writes to a file and starts."""
# run() takes each file as a path, where `node --test <path>` reads it as a glob. Node 22's junit
# reporter names no case's file, so this one writes it from the events. A test child inherits
# the driver's own node options, -e among them, so the driver is a file.
NODE_TEST = r"""import { createWriteStream, readFileSync } from 'node:fs';
import { run } from 'node:test';
import { spec } from 'node:test/reporters';
const [list, report] = process.argv.slice(2);
const text = (value) => String(value)
  .replace(/[^\t\n\r\x20-\uD7FF\uE000-\uFFFD\u{10000}-\u{10FFFF}]/gu, '')
  .replace(/[&<>"\t\n\r]/g, (c) => `&#${c.charCodeAt(0)};`);
async function* junit(events) {
  yield '<?xml version="1.0" encoding="utf-8"?>\n<testsuites>\n';
  // A test's children report before it: had[n], the test at nesting n reported one.
  const had = [];
  for await (const { type, data } of events) {
    if (type !== 'test:pass' && type !== 'test:fail') continue;
    const parent = had[data.nesting];
    [had[data.nesting], had[data.nesting - 1]] = [false, true];
    // A case is a leaf test, or a suite that failed with no test inside to say so.
    if (!parent && (data.details.type !== 'suite' || type === 'test:fail')) {
      const end = data.skip !== undefined || data.todo !== undefined ? '<skipped/>'
        : type === 'test:fail' ? `<failure message="${text(data.details.error.message)}"/>` : '';
      yield `<testcase name="${text(data.name)}" file="${text(data.file)}"`
        + ` time="${data.details.duration_ms / 1000}">${end}</testcase>\n`;
    }
  }
  yield '</testsuites>\n';
}
// Failed until a summary says otherwise, so a Node without test:summary fails closed.
process.exitCode = 1;
// Input deadline's interrupt ends the run as a whole, so the report is still complete XML.
const stop = new AbortController();
for (const name of ['SIGINT', 'SIGBREAK']) process.once(name, () => stop.abort());
const stream = run({ files: JSON.parse(readFileSync(list, 'utf-8')), signal: stop.signal });
// node --test's status, from the last summary, the whole run's: a failing todo test fires
// test:fail and fails nothing.
stream.on('test:summary', (summary) => { process.exitCode = summary.success ? 0 : 1; });
stream.compose(spec).pipe(process.stdout);
stream.compose(junit).pipe(createWriteStream(report));
"""
