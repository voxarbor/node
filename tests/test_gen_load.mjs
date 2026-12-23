// The node's own render is not "someone else": node tests/test_gen_load.mjs
import assert from "node:assert/strict";
import fs from "node:fs";

const src = fs.readFileSync(new URL("../services/gen/server.mjs", import.meta.url), "utf8");
const fn = src.match(/^async function sampleLoad\(\) \{\n[\s\S]*?^\}/m)[0];
const w = { t: 0, load1: 0, running: null, load: { busySince: null, external: false } };
const sample = new Function("w", `const HOST_CORES = 10, DEVICE = "cpu", os = { loadavg: () => [w.load1] }, now = () => w.t, load = w.load;
  ${fn.replace("(running)", "(w.running)")}
  return sampleLoad;`)(w);
const pass = async (seconds) => { for (let i = 0; i < seconds; i += 5) { w.t += 5; await sample(); } };

// parts one after another: the load average they leave behind is the node's own
w.load1 = 16;
for (let i = 0; i < 5; i++) {
  w.running = {}; await pass(40);
  w.running = null; await pass(10);
  assert.equal(w.load.external, false, `stopped itself after part ${i + 1}`);
}
await pass(65);   // still loaded a minute after the last part: someone else
assert.equal(w.load.external, true);
w.load1 = 2; await pass(5);
assert.equal(w.load.external, false);
console.log("own load ok");
