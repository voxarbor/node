// One Remotion part, run by server.mjs as a child process (killed on cancel). Reads the job as JSON on stdin and
// writes JSON lines on stdout: {type:"info", frames_total, fps, width, height, seconds}, {type:"progress",
// frames_done, progress}, {type:"done", file, frames, seconds}, {type:"error", code, message[, frames_total]}.
import fs from "node:fs";
import path from "node:path";
import { createRequire } from "node:module";
import { fileURLToPath, pathToFileURL } from "node:url";

const out = (o) => process.stdout.write(JSON.stringify(o) + "\n");
let input = "";
for await (const chunk of process.stdin) input += chunk;
const job = JSON.parse(input);
const chromiumOptions = { gl: job.gl || null };
const TIMEOUT_MS = 120_000;  // delayRender: a big media file on a loaded node takes over Remotion's 30 s
// the renderer of the bundle's Remotion version: the newest in /app/node_modules, older ones in /app/versions/<v>
// (a transition: both render with the same Chrome Headless Shell, downloaded once by the newest)
const HERE = path.dirname(fileURLToPath(import.meta.url));
const root = job.remotion_dir || HERE;
const { renderMedia, selectComposition } = await import(
  pathToFileURL(createRequire(path.join(root, "package.json")).resolve("@remotion/renderer")).href);
const SHELLS = path.join(HERE, "node_modules", ".remotion", "chrome-headless-shell");
const found = (() => { try { return fs.readdirSync(SHELLS, { recursive: true }); } catch { return []; } })()
  .find((f) => ["chrome-headless-shell", "chrome-headless-shell.exe"].includes(path.basename(f)) && fs.statSync(path.join(SHELLS, f)).isFile());
const browserExecutable = found ? path.join(SHELLS, found) : null;  // null: the renderer finds or fetches its own

try {
  const comp = await selectComposition({ serveUrl: job.serveUrl, id: job.composition, inputProps: job.props || {},
                                         chromiumOptions, browserExecutable, logLevel: "error",
                                         timeoutInMilliseconds: TIMEOUT_MS,
                                         offthreadVideoCacheSizeInBytes: job.video_cache || null });
  const info = { frames_total: comp.durationInFrames, fps: comp.fps, width: comp.width, height: comp.height,
                 seconds: comp.durationInFrames / comp.fps };
  out({ type: "info", ...info });
  if (job.part === "info") process.exit(0);
  const [a, b] = job.frames || [0, comp.durationInFrames - 1];
  if (b >= comp.durationInFrames) {
    out({ type: "error", code: "frames_out_of_range", frames_total: comp.durationInFrames,
          message: `frames ${a}-${b}: the composition has ${comp.durationInFrames} frames (0-${comp.durationInFrames - 1})` });
    process.exit(3);
  }
  const frames = b - a + 1;
  // the encoder gets an even size (Remotion drops the odd pixel). A draft (scale below 1): each side of the video is
  // the even number nearest to side x scale
  const even = (n) => n - (n % 2);
  const scale = job.scale ?? 1;
  const [w, h] = [even(comp.width), even(comp.height)];
  const [W, H] = [w, h].map((n) => Math.max(2, 2 * Math.round((n * scale) / 2)));
  // Remotion's own scale draws only where both sides come out whole (and even): it draws at the next such factor,
  // k / gcd(w, h), and ffmpeg makes the rest
  let factor = 1;
  if (scale < 1) {
    let g = w, rest = h;
    while (rest) [g, rest] = [rest, g % rest];
    const fits = (f) => [w * f, h * f].every((n) => Number.isInteger(n) && n % 2 === 0);
    let k = Math.max(1, Math.ceil(Math.max((W * g) / w, (H * g) / h) - 1e-9));
    while (k < g && !fits(k / g)) k++;
    factor = k / g;
  }
  // filters before the colour conversion: the draft's exact size; and screenshots are png on a transparent page, whose
  // alpha the conversion to yuv would drop (a fade would come out at full strength): blend onto black first. "copy,"
  // marks the raw frames of shared memory, which are on black already
  const size = scale < 1 ? `${W}:${H}` : "";
  const before = (v) => (v.startsWith("copy,") ? (size ? `copy,scale=${size},${v.slice(5)}` : v)
    : `scale=${size && `${size}:`}alphablend=uniform_color,format=rgb24,${v}`);
  const filtered = (args) => args.map((v, i) => (args[i - 1] === "-vf" ? before(v) : v));
  let last = 0;
  const told = ({ renderedFrames, progress }) => {
    const now = Date.now();
    if (now - last <= 1000 && progress < 1) return;
    last = now;
    out({ type: "progress", frames_done: renderedFrames, progress: Math.min(1, renderedFrames / frames) });
  };
  const common = { composition: comp, serveUrl: job.serveUrl, inputProps: job.props || {}, frameRange: [a, b],
                   outputLocation: job.output, chromiumOptions, browserExecutable, logLevel: "error", overwrite: true,
                   concurrency: job.concurrency || null, timeoutInMilliseconds: TIMEOUT_MS, onProgress: told,
                   // the decoded video frames kept: Remotion's own default takes half of the free memory
                   offthreadVideoCacheSizeInBytes: job.video_cache || null,
                   mediaCacheSizeInBytes: job.video_cache || null };
  if (job.part === "audio") {
    // audio only: WAV (Remotion's sample rate is 48 kHz); the coordinator encodes aac/opus when muxing
    await renderMedia({ ...common, codec: "wav" });
  } else {
    await renderMedia({
      ...common, codec: job.codec, crf: job.crf, pixelFormat: job.pix_fmt, muted: true,
      // a draft: the composition as scale 1 draws it (even sides, so Remotion takes no more off them), made smaller
      ...(scale < 1 && { composition: { ...comp, width: w, height: h }, scale: factor }),
      x264Preset: job.codec === "h264" ? "medium" : undefined,  // the same encoder settings on every node
      // the picture is the same on every node, however it takes the frames: Remotion's shared-memory capture (Linux)
      // gives raw RGB, its fallback (Windows; Linux with /dev/shm full) screenshots, JPEG by default: yuvj420p, BT.601
      colorSpace: "bt709", imageFormat: "png", disableSharedMemoryCapture: job.shared_memory === false,
      // and so are the headers: only the screenshots carry an aspect ratio (1:1), and concat -c copy keeps one SPS
      ffmpegOverride: ({ type, args }) => (type === "pre-stitcher"
        ? [...filtered(args.slice(0, -2)), "-aspect", `${W}:${H}`, ...args.slice(-2)] : args),
    });
  }
  out({ type: "done", file: job.output, frames, seconds: frames / comp.fps,
        ...(job.part !== "audio" && { width: W, height: H }) });
} catch (e) {
  const msg = String(e && e.message || e);
  const code = /Could not find composition|No composition with the ID/i.test(msg) ? "no_composition" : "render_failed";
  out({ type: "error", code, message: msg.slice(0, 500) });
  process.exit(2);
}
