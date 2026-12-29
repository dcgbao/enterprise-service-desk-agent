import assert from "node:assert/strict";
import test from "node:test";

import { GET } from "../app/health/route.ts";
import nextConfig from "../next.config.ts";

test("the health handler returns a minimal uncached response", async () => {
  const response = GET();
  assert.equal(response.status, 200);
  assert.equal(response.headers.get("cache-control"), "no-store");
  assert.deepEqual(await response.json(), { status: "ok" });
});

test("the frontend uses standalone output", () => {
  assert.equal(nextConfig.output, "standalone");
});

test("API rewrite configuration", async (context) => {
  const previous = process.env.API_ORIGIN;
  context.after(() => {
    if (previous === undefined) delete process.env.API_ORIGIN;
    else process.env.API_ORIGIN = previous;
  });

  await context.test("a configured origin preserves the API prefix", async () => {
    process.env.API_ORIGIN = "http://api:8000";
    assert.deepEqual(await nextConfig.rewrites(), [
      { source: "/api/:path*", destination: "http://api:8000/api/:path*" },
    ]);
  });

  await context.test("an unset origin defaults to the local API", async () => {
    delete process.env.API_ORIGIN;
    assert.deepEqual(await nextConfig.rewrites(), [
      { source: "/api/:path*", destination: "http://127.0.0.1:8000/api/:path*" },
    ]);
  });

  await context.test("an empty origin disables rewrites", async () => {
    process.env.API_ORIGIN = "";
    assert.deepEqual(await nextConfig.rewrites(), []);
  });

  await context.test("invalid non-empty origins fail without exposing credentials", async () => {
    for (const origin of [
      " ", "ftp://api", "http://user:secret@api:8000",
      "https://api/path", "https://api/?mode=local", "https://api/#fragment",
    ]) {
      process.env.API_ORIGIN = origin;
      await assert.rejects(nextConfig.rewrites(), (error) => {
        assert.match(error.message, /Set API_ORIGIN/);
        assert.doesNotMatch(error.message, /secret/);
        return true;
      });
    }
  });
});
