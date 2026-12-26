import http from "node:http";
import { clientIp, trustedEdges } from "./client-ip.mjs";

/** @import { IncomingMessage, OutgoingHttpHeaders, ServerResponse } from "node:http" */

const API = process.env.BABA_API_URL || "http://api:8080";
const GO2RTC = process.env.BABA_GO2RTC_URL || "http://host.docker.internal:1984";
const EDGES = trustedEdges(process.env.BABA_TRUSTED_EDGES);
const password = process.env.BABA_GO2RTC_API_PASSWORD || "";
const authorization =
  "Basic " +
  Buffer.from(`${process.env.BABA_GO2RTC_API_USER || "baba"}:${password}`).toString("base64");
/** @type {Map<string, { role: string, until: number }>} */
const authCache = new Map();
const DROPPED = new Set([
  "cf-connecting-ip",
  "x-real-ip",
  "true-client-ip",
  "forwarded",
  "x-forwarded-for",
]);
const MEDIA_PATHS = new Set(["/api/stream.mp4", "/api/stream.mjpeg", "/api/frame.jpeg"]);
const FRAME_SIZE = new Set(["width", "height"]);
// eslint-disable-next-line no-control-regex -- control characters are what this pattern is there to refuse
const UNSAFE_IN_PATH = /[%\\\x00-\x20]/;

export function assertProxyConfig() {
  if (!password)
    throw new Error("BABA_GO2RTC_API_PASSWORD is required — run ./install.sh --upgrade");
}

/**
 * @param {string} url
 * @param {string} base
 * @param {string} prefix
 */
export function proxyTarget(url, base, prefix) {
  const rest = url.slice(prefix.length) || "/";
  const q = rest.indexOf("?");
  let path;
  try {
    path = decodeURIComponent(q === -1 ? rest : rest.slice(0, q));
  } catch {
    return null;
  }
  if (
    !path.startsWith("/") ||
    path.startsWith("//") ||
    UNSAFE_IN_PATH.test(path) ||
    /(?:^|\/)\.{1,2}(?:\/|$)/.test(path)
  )
    return null;
  const target = new URL(base);
  target.pathname = path;
  target.search = q === -1 ? "" : rest.slice(q);
  return target;
}

/**
 * @param {URL | null} target
 * @param {string | undefined} method
 * @returns {target is URL}
 */
function mediaRequest(target, method) {
  return (
    target !== null && (method === "GET" || method === "HEAD") && MEDIA_PATHS.has(target.pathname)
  );
}

/**
 * @param {URL | null} target
 * @param {string | undefined} method
 */
export function mediaStream(target, method) {
  if (!mediaRequest(target, method)) return null;
  const src = target.searchParams.getAll("src");
  if (src.length !== 1) return null;
  for (const [key, value] of target.searchParams) {
    if (key === "src") continue;
    if (
      target.pathname !== "/api/frame.jpeg" ||
      !FRAME_SIZE.has(key) ||
      !/^[1-9][0-9]{0,3}$/.test(value)
    )
      return null;
  }
  return /^[a-z0-9][a-z0-9_-]{0,127}$/.test(src[0]) ? src[0] : null;
}

// A peer checks its credential with a media path that names no stream: go2rtc
// answers "stream not found" without opening a camera, and there is nothing to
// authorize. Refusing it reads as a rejected key on the peer's side.
/**
 * @param {URL | null} target
 * @param {string | undefined} method
 */
export function credentialProbe(target, method) {
  return mediaRequest(target, method) && target.search === "";
}

/**
 * @param {ServerResponse} res
 * @param {number} status
 * @param {string} detail
 */
function fail(res, status, detail) {
  res.writeHead(status, { "content-type": "application/json", "cache-control": "no-store" });
  res.end(JSON.stringify({ detail }));
}

/**
 * @param {unknown} value
 * @returns {value is Record<string, unknown>}
 */
const isRecord = (value) => typeof value === "object" && value !== null;

/**
 * @param {IncomingMessage} req
 * @param {string} path
 * @returns {Promise<Record<string, unknown> | null>}
 */
function probe(req, path) {
  /** @type {OutgoingHttpHeaders} */
  const headers = {};
  if (req.headers.cookie) headers.cookie = req.headers.cookie;
  if (req.headers["x-peer-key"]) headers["x-peer-key"] = req.headers["x-peer-key"];
  return new Promise((resolve) => {
    const request = http.get(new URL(path, API), { headers, timeout: 5000 }, (response) => {
      let body = "";
      response.setEncoding("utf8");
      response.on("data", (/** @type {string} */ chunk) => {
        if (body.length < 4096) body += chunk;
        else request.destroy();
      });
      response.on("error", () => {
        resolve(null);
      });
      response.on("end", () => {
        if (response.statusCode !== 200) {
          resolve(null);
          return;
        }
        try {
          /** @type {unknown} */
          const parsed = JSON.parse(body);
          resolve(isRecord(parsed) ? parsed : null);
        } catch {
          resolve(null);
        }
      });
    });
    request.on("error", () => {
      resolve(null);
    });
    request.on("timeout", () => {
      request.destroy();
      resolve(null);
    });
  });
}

/** @param {IncomingMessage} req */
async function roleOf(req) {
  const peerKey = req.headers["x-peer-key"];
  const credential = peerKey ? `k:${String(peerKey)}` : req.headers.cookie;
  if (!credential) return "";
  const cached = authCache.get(credential);
  if (cached && cached.until > Date.now()) return cached.role;
  const role = (await probe(req, "/auth/me"))?.role;
  if (role !== "admin" && role !== "operator" && role !== "viewer") return "";
  if (authCache.size >= 512) authCache.clear();
  authCache.set(credential, { role, until: Date.now() + 30_000 });
  return role;
}

/**
 * @param {IncomingMessage} req
 * @param {ServerResponse} res
 * @param {URL} target
 */
function forward(req, res, target, media = false) {
  /** @type {OutgoingHttpHeaders} */
  const headers = Object.fromEntries(
    Object.entries(req.headers).filter(([key]) => !DROPPED.has(key)),
  );
  headers.host = target.host;
  const client = clientIp(req.socket.remoteAddress, req.headers, EDGES);
  if (client) headers["x-forwarded-for"] = client;
  if (media) {
    headers.authorization = authorization;
    delete headers.cookie;
    delete headers["x-peer-key"];
  }
  const upstream = http.request(target, { method: req.method, headers }, (response) => {
    res.writeHead(response.statusCode ?? 502, {
      ...response.headers,
      ...(media ? { "cache-control": "no-store" } : {}),
    });
    response.pipe(res);
  });
  upstream.on("error", () => {
    if (!res.headersSent) fail(res, 502, "upstream unavailable");
    else res.end();
  });
  res.on("close", () => upstream.destroy());
  req.pipe(upstream);
}

/**
 * @param {IncomingMessage} req
 * @param {ServerResponse} res
 * @param {URL} target
 */
async function forwardGo2rtc(req, res, target) {
  const role = await roleOf(req);
  if (!role) {
    fail(res, 401, "not authenticated");
    return;
  }
  if (role !== "admin" && !credentialProbe(target, req.method)) {
    const stream = mediaStream(target, req.method);
    if (!stream) {
      fail(res, 403, "go2rtc request requires admin role");
      return;
    }
    const access = await probe(req, `/cameras/stream-access/${encodeURIComponent(stream)}`);
    if (access?.stream !== stream) {
      fail(res, 403, "camera stream access denied");
      return;
    }
  }
  forward(req, res, target, true);
}

/**
 * @param {IncomingMessage} req
 * @param {ServerResponse} res
 */
export function handleProxy(req, res) {
  const url = req.url || "/";
  const api = url === "/api" || url.startsWith("/api/");
  const media = url === "/go2rtc" || url.startsWith("/go2rtc/");
  if (!api && !media) return false;
  const target = proxyTarget(url, api ? API : GO2RTC, api ? "/api" : "/go2rtc");
  if (!target) {
    fail(res, 400, "bad request path");
    return true;
  }
  if (api) forward(req, res, target);
  else
    forwardGo2rtc(req, res, target).catch(() => {
      if (!res.headersSent) fail(res, 502, "authorization unavailable");
      else res.end();
    });
  return true;
}
