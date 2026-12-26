import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import adapterNode from "@sveltejs/adapter-node";
import adapterStatic from "@sveltejs/adapter-static";
import { vitePreprocess } from "@sveltejs/vite-plugin-svelte";
import { sveltekit } from "@sveltejs/kit/vite";
import tailwindcss from "@tailwindcss/vite";
import { defineConfig } from "vite";
import { assertProxyConfig, handleProxy } from "./proxy.mjs";

const publicHosts = (process.env.BABA_CORS_ORIGINS ?? "")
  .split(",")
  .map((origin) =>
    origin
      .trim()
      .replace(/^https?:\/\//, "")
      .replace(/:\d+$/, ""),
  )
  .filter(Boolean);

// BABA_DEMO=1 builds the public, backend-less demo: a static SPA (adapter-static
// with a 200.html fallback) whose network layer is swapped by static/demo-net.js.
// Production keeps adapter-node untouched.
const demo = process.env.BABA_DEMO === "1";

// Kit allows the scripts it inlines itself (a nonce on SSR pages, a hash on the
// demo's prerendered fallback). The theme script in app.html is allowed by its
// hash, read from the file so it cannot drift from what is served. Inline style
// stays allowed: Svelte binds `style=` attributes, and with 'unsafe-inline'
// present Kit adds no style nonce that would cancel it. Live video is a
// MediaSource behind a blob: URL, and the search preview is a blob: image.
const appHtml = readFileSync(new URL("./src/app.html", import.meta.url), "utf8");
const inlineScripts = [...appHtml.matchAll(/<script>([\s\S]*?)<\/script>/g)].map(
  ([, body]) => `sha256-${createHash("sha256").update(body).digest("base64")}` as const,
);

const csp: NonNullable<Parameters<typeof sveltekit>[0]>["csp"] = {
  mode: "auto",
  directives: {
    "default-src": ["self"],
    "script-src": ["self", ...inlineScripts],
    "style-src": ["self", "unsafe-inline"],
    "img-src": ["self", "data:", "blob:"],
    "media-src": ["self", "blob:"],
    "connect-src": ["self"],
    "font-src": ["self"],
    "manifest-src": ["self"],
    "object-src": ["none"],
    "base-uri": ["self"],
    "form-action": ["self"],
    "frame-ancestors": ["none"],
  },
};

export default defineConfig({
  plugins: [
    tailwindcss(),
    sveltekit({
      preprocess: vitePreprocess(),
      adapter: demo ? adapterStatic({ fallback: "index.html", strict: false }) : adapterNode(),
      csp,
    }),
    {
      name: "baba-proxy",
      configureServer(server) {
        assertProxyConfig();
        server.middlewares.use((req, res, next) => {
          if (!handleProxy(req, res)) next();
        });
      },
    },
  ],
  server: {
    host: "0.0.0.0",
    port: 5173,
    strictPort: true,
    allowedHosts: [...publicHosts, "localhost", "127.0.0.1"],
  },
});
