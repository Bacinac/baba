import http from "node:http";
import { assertProxyConfig, handleProxy } from "./proxy.mjs";

// The handler exists only once the application is built, and a literal import
// would have the type check read the whole build output wherever one lies.
// eslint-disable-next-line @typescript-eslint/no-unsafe-assignment -- the linter's syntax tree drops the parentheses that carry a JSDoc cast
const { handler } = /** @type {{ handler: http.RequestListener }} */ (
  await import(new URL("./build/handler.js", import.meta.url).href)
);

assertProxyConfig();
const PORT = Number(process.env.PORT || 5173);

// Every response, proxied api and media included. A page's own
// Content-Security-Policy comes from Kit (it alone knows the page's nonce) and
// replaces this one, which only forbids framing everywhere else.
const SECURITY_HEADERS = {
  "strict-transport-security": "max-age=31536000",
  "x-content-type-options": "nosniff",
  "referrer-policy": "same-origin",
  "x-frame-options": "DENY",
  "content-security-policy": "frame-ancestors 'none'",
  "cross-origin-opener-policy": "same-origin",
};

const server = http.createServer((req, res) => {
  for (const [name, value] of Object.entries(SECURITY_HEADERS)) res.setHeader(name, value);
  if (handleProxy(req, res)) return;
  if (req.url === "/favicon.ico") res.setHeader("content-type", "image/x-icon");
  handler(req, res);
});

server.listen(PORT, "0.0.0.0", () => {
  console.log(`baba-web (production) listening on :${PORT}`);
});
for (const signal of ["SIGTERM", "SIGINT"]) {
  process.once(signal, () => {
    server.close(() => process.exit(0));
    server.closeAllConnections();
  });
}
