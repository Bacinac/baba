// Opens every screen of a built demo and fails on the first one that throws or
// logs an error: a recording the frontend has outgrown otherwise reaches the
// public site as a broken page.
//
//   node check_site.mjs <site-dir> <fixtures.json>
import fs from "node:fs";
import http from "node:http";
import path from "node:path";
import { chromium } from "playwright";

const [site, fixturesPath] = process.argv.slice(2);
const fixtures = JSON.parse(fs.readFileSync(fixturesPath, "utf8"));

// The screens the recorder walks are the screens the demo has.
const recorder = fs.readFileSync(new URL("./record_baba.py", import.meta.url), "utf8");
const listed = /STATIC_ROUTES = \[([^\]]*)\]/.exec(recorder);
if (!listed) throw new Error("no STATIC_ROUTES in record_baba.py");
const routes = [...listed[1].matchAll(/"([^"]+)"/g)].map((m) => m[1]);

const cameras = Array.isArray(fixtures["/cameras"]) ? fixtures["/cameras"] : [];
for (const camera of cameras.slice(0, 1)) {
  routes.push(`/live/${camera.slug}`, `/settings/cameras/${camera.id}`);
}
const recorded = Object.keys(fixtures).find((key) => /^\/identities\/[^/?]+$/.test(key));
if (recorded && recorded !== "/identities/anon-groups") routes.push(recorded);

// Cloudflare Pages' _redirects, as far as the demo uses it: `<from> <to> 200`
// with a trailing splat, an existing file always first.
const rewrites = fs
  .readFileSync(path.join(site, "_redirects"), "utf8")
  .split("\n")
  .map((line) => line.trim().split(/\s+/))
  .filter((parts) => parts.length >= 2 && !parts[0].startsWith("#"));

const TYPES = {
  ".html": "text/html",
  ".js": "text/javascript",
  ".css": "text/css",
  ".json": "application/json",
  ".jpg": "image/jpeg",
  ".png": "image/png",
  ".svg": "image/svg+xml",
  ".mp4": "video/mp4",
  ".webmanifest": "application/manifest+json",
};

function fileFor(urlPath) {
  const own = path.join(site, path.normalize(urlPath));
  if (own.startsWith(site) && fs.existsSync(own) && fs.statSync(own).isFile()) return own;
  for (const [from, to] of rewrites) {
    const hit = from.endsWith("*") ? urlPath.startsWith(from.slice(0, -1)) : urlPath === from;
    if (hit) return path.join(site, to);
  }
  return null;
}

const server = http.createServer((req, res) => {
  const urlPath = decodeURIComponent(new URL(req.url ?? "/", "http://demo").pathname);
  const file = fileFor(urlPath);
  if (!file) {
    res.writeHead(404).end();
    return;
  }
  const type = urlPath.startsWith("/api/cameras/") ? "image/jpeg" : TYPES[path.extname(file)];
  res.writeHead(200, { "content-type": type ?? "application/octet-stream" });
  fs.createReadStream(file).pipe(res);
});
await new Promise((resolve) => server.listen(0, "127.0.0.1", () => resolve(undefined)));
const address = server.address();
if (address === null || typeof address === "string") throw new Error("no port to serve on");
const base = `http://127.0.0.1:${address.port}`;

const browser = await chromium.launch();
const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
/** @type {string[]} */
let errors = [];
page.on("pageerror", (error) => errors.push(String(error)));
page.on("console", (message) => {
  if (message.type() === "error") errors.push(message.text());
});

let broken = 0;
for (const route of routes) {
  errors = [];
  await page.goto(base + route, { waitUntil: "networkidle", timeout: 45000 });
  await page.waitForTimeout(500);
  if (errors.length === 0) continue;
  broken += 1;
  console.error(`✗ ${route}`);
  for (const error of new Set(errors)) console.error(`    ${error.slice(0, 300)}`);
}
await browser.close();
server.close();
if (broken > 0) {
  console.error(`${broken} of ${routes.length} demo screens are broken`);
  process.exit(1);
}
console.log(`${routes.length} demo screens open clean`);
