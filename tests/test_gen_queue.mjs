// A part forgotten (canceled) while it is put back for memory does not stop the queue: node tests/test_gen_queue.mjs
import assert from "node:assert/strict";
import fs from "node:fs";

const src = fs.readFileSync(new URL("../services/gen/server.mjs", import.meta.url), "utf8");
const pumpSrc = src.match(/^async function pump\(\) \{\n[\s\S]*?^\}/m)[0];
const jobs = new Map(["gone", "next"].map((id) => [id, { id, status: "queued" }]));
const queue = ["gone"], done = [];
const work = async (job) => {
  if (job.id === "gone") { jobs.delete("gone"); queue.unshift("gone"); job.status = "queued"; return; }
  job.status = "done"; done.push(job.id);
};
const pump = new Function("jobs", "queue", "work", `let running = null;
  const draining = () => false, busyReason = async () => null, log = () => {}, now = () => 0, cancel = () => {}, fsp = {}, setImmediate = () => {};
  ${pumpSrc}
  return pump;`)(jobs, queue, work);
await pump();
queue.push("next");
await pump();
await pump();
assert.deepEqual(done, ["next"]);

// and such a part is not put back at all: after the last wait of its start it is asked again whether it was canceled
const start = src.match(/^async function work\(job\) \{\n[\s\S]*?^\}/m)[0];
const back = start.slice(0, start.indexOf("queue.unshift(job.id)"));
assert.ok(back.lastIndexOf('job.status === "canceled"') > back.lastIndexOf("await "), "an await between the last check and the queue");
console.log("queue ok");
