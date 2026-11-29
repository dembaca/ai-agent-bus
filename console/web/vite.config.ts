/// <reference types="vitest/config" />
import { defineConfig, loadEnv } from "vite"
import react from "@vitejs/plugin-react"

// The operator console's browser app (ADR-015 point 14: React with
// TypeScript, built with Vite, as site/ already is). Not published anywhere:
// the built bundle is served by the console server later; nothing to set
// in `base`. The app talks to a mock of the console API unless
// VITE_CB_CONSOLE_API names a real server.
export default defineConfig(({ mode }) => {
  // The old name is no longer read since 0.106.0 (docs/env-names.md, "refuse,
  // never ignore"), as at the server's start: set alone it refuses the build,
  // set to a different value it refuses too, the same value passes with a
  // warning that it can go. The app reads the new name only (main.tsx).
  const env = loadEnv(mode, ".", "VITE_")
  const newer = env.VITE_CB_CONSOLE_API
  const older = env.VITE_CONSOLE_API
  if (older !== undefined) {
    if (newer === undefined) {
      throw new Error("VITE_CONSOLE_API is no longer read since 0.106.0;"
        + " set VITE_CB_CONSOLE_API instead")
    }
    if (newer !== older) {
      throw new Error("VITE_CB_CONSOLE_API and VITE_CONSOLE_API are both set"
        + " and differ: keep VITE_CB_CONSOLE_API")
    }
    console.warn("VITE_CONSOLE_API is no longer read since 0.106.0 and can go:"
      + " VITE_CB_CONSOLE_API holds the same value")
  }
  return {
    plugins: [react()],
    // the Asks test reads Asks.css as text: vitest blanks stylesheets unless told
    test: { css: { include: [/Asks\.css/] } },
    build: {
      outDir: "dist",
      emptyOutDir: true,
    },
    // Development against a local console server (the login's cookie is
    // same-origin, so the API is proxied, never cross-origin):
    //   server: { proxy: { "/v1": "http://127.0.0.1:8747" } },
    // with `VITE_CB_CONSOLE_API=""` — the same shapes the built app serves.
  }
})
