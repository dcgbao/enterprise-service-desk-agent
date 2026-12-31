/**
 * T10 three-session browser integration test with API restart.
 *
 * Exercises the full equipment workflow (AC-03 + insufficient inventory + draft edit/cancel
 * + unauthorized access checks) using:
 * - Real headless Chrome with 3 isolated browser contexts (Requester, Approver, Support)
 * - Real built Next.js server with same-origin /api rewrite
 * - Real FastAPI application (restarted mid-workflow) with mocked OpenAI HTTP transport
 * - Disposable Docker PostgreSQL 17 container with real runtime privileges
 *
 * Run from frontend/: node tests/browser_equipment_workflow.mjs
 */

import assert from "node:assert/strict";
import { execFileSync, spawn } from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs";
import net from "node:net";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const FRONTEND_DIR = path.resolve(__dirname, "..");
const REPO_ROOT = path.resolve(FRONTEND_DIR, "..");
const BACKEND_DIR = path.join(REPO_ROOT, "backend");

function findChrome() {
  const candidates = [
    process.env.CHROME_PATH,
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/usr/bin/google-chrome",
    "/usr/bin/chromium",
  ].filter(Boolean);
  for (const candidate of candidates) {
    if (fs.existsSync(candidate)) return candidate;
  }
  throw new Error("Chrome executable not found. Set CHROME_PATH.");
}

function getFreePort() {
  return new Promise((resolve, reject) => {
    const server = net.createServer();
    server.listen(0, "127.0.0.1", () => {
      const address = server.address();
      server.close(() => resolve(address.port));
    });
    server.on("error", reject);
  });
}

async function waitForHttp(url, timeoutMs = 30000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      const res = await fetch(url);
      if (res.ok) return;
    } catch {
      // Retry until ready.
    }
    await new Promise((r) => setTimeout(r, 250));
  }
  throw new Error(`Timed out waiting for ${url}`);
}

class CDPClient {
  constructor(wsUrl) {
    this.wsUrl = wsUrl;
    this.nextId = 1;
    this.pending = new Map();
  }

  async connect() {
    this.ws = new WebSocket(this.wsUrl);
    await new Promise((resolve, reject) => {
      this.ws.addEventListener("open", resolve, { once: true });
      this.ws.addEventListener("error", reject, { once: true });
    });
    this.ws.addEventListener("message", (event) => {
      const msg = JSON.parse(String(event.data));
      if (msg.id && this.pending.has(msg.id)) {
        const { resolve, reject } = this.pending.get(msg.id);
        this.pending.delete(msg.id);
        if (msg.error) {
          reject(new Error(`CDP error ${msg.error.code}: ${msg.error.message}`));
        } else {
          resolve(msg.result);
        }
      }
    });
  }

  send(method, params = {}, sessionId = undefined) {
    const id = this.nextId++;
    const payload = sessionId ? { id, method, params, sessionId } : { id, method, params };
    return new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject });
      this.ws.send(JSON.stringify(payload));
    });
  }

  close() {
    this.ws?.close();
  }
}

class BrowserSession {
  constructor(cdp, contextId, targetId, sessionId) {
    this.cdp = cdp;
    this.contextId = contextId;
    this.targetId = targetId;
    this.sessionId = sessionId;
  }

  async goto(url) {
    await this.cdp.send("Page.navigate", { url }, this.sessionId);
    await this.waitFor(() => "document.readyState === 'complete'");
  }

  async reload() {
    await this.cdp.send("Page.reload", { ignoreCache: true }, this.sessionId);
    await this.waitFor(() => "document.readyState === 'complete'");
  }

  async eval(expression) {
    const res = await this.cdp.send(
      "Runtime.evaluate",
      { expression, awaitPromise: true, returnByValue: true },
      this.sessionId,
    );
    if (res.exceptionDetails) {
      throw new Error(`Page eval error: ${res.exceptionDetails.text}`);
    }
    return res.result?.value;
  }

  async waitFor(predicateJs, timeoutMs = 15000, description = "condition") {
    const deadline = Date.now() + timeoutMs;
    const expr = typeof predicateJs === "function" ? predicateJs() : predicateJs;
    while (Date.now() < deadline) {
      const val = await this.eval(expr);
      if (val) return val;
      await new Promise((r) => setTimeout(r, 150));
    }
    const text = await this.eval("document.body ? document.body.innerText : ''");
    const href = await this.eval("location.href");
    throw new Error(`Timed out waiting for ${description} at ${href}\nVisible text:\n${text}`);
  }

  async waitForText(substring, timeoutMs = 15000) {
    return this.waitFor(
      `Boolean(document.body && document.body.innerText.includes(${JSON.stringify(substring)}))`,
      timeoutMs,
      `text "${substring}"`,
    );
  }

  async waitForDraftVersion(version, timeoutMs = 15000) {
    return this.waitFor(
      `document.querySelector('[data-draft-version]')?.getAttribute('data-draft-version') === ${JSON.stringify(String(version))}`,
      timeoutMs,
      `draft version ${version}`,
    );
  }

  async fill(selector, value) {
    await this.waitFor(
      `Boolean(document.querySelector(${JSON.stringify(selector)}))`,
      10000,
      `selector ${selector}`,
    );
    const ok = await this.eval(`(() => {
      const el = document.querySelector(${JSON.stringify(selector)});
      if (!el) return false;
      const proto = el.tagName === 'TEXTAREA'
        ? HTMLTextAreaElement.prototype
        : HTMLInputElement.prototype;
      const setter = Object.getOwnPropertyDescriptor(proto, 'value').set;
      setter.call(el, ${JSON.stringify(value)});
      el.dispatchEvent(new Event('input', { bubbles: true }));
      el.dispatchEvent(new Event('change', { bubbles: true }));
      return true;
    })()`);
    assert.equal(ok, true, `Failed to fill ${selector}`);
  }

  async clickButton(label) {
    await this.waitFor(
      `Array.from(document.querySelectorAll('button')).some((b) => !b.disabled && b.innerText.trim() === ${JSON.stringify(label)})`,
      15000,
      `enabled button "${label}"`,
    );
    const clicked = await this.eval(`(() => {
      const btn = Array.from(document.querySelectorAll('button'))
        .find((b) => !b.disabled && b.innerText.trim() === ${JSON.stringify(label)});
      if (!btn) return false;
      btn.click();
      return true;
    })()`);
    assert.equal(clicked, true, `Failed to click button "${label}"`);
  }

  async clickLink(label) {
    await this.waitFor(
      `Array.from(document.querySelectorAll('a')).some((a) => a.innerText.trim().includes(${JSON.stringify(label)}))`,
      15000,
      `link "${label}"`,
    );
    const clicked = await this.eval(`(() => {
      const link = Array.from(document.querySelectorAll('a'))
        .find((a) => a.innerText.trim().includes(${JSON.stringify(label)}));
      if (!link) return false;
      link.click();
      return true;
    })()`);
    assert.equal(clicked, true, `Failed to click link "${label}"`);
  }

  async currentUrl() {
    return this.eval("location.href");
  }

  async bodyText() {
    return this.eval("document.body.innerText");
  }

  async navLinks() {
    return this.eval(
      `Array.from(document.querySelectorAll('nav[aria-label="Workspaces"] a')).map((a) => a.innerText.trim())`,
    );
  }
}

async function createSession(cdp) {
  const { browserContextId } = await cdp.send("Target.createBrowserContext");
  const { targetId } = await cdp.send("Target.createTarget", {
    url: "about:blank",
    browserContextId,
  });
  const { sessionId } = await cdp.send("Target.attachToTarget", { targetId, flatten: true });
  await cdp.send("Page.enable", {}, sessionId);
  await cdp.send("Runtime.enable", {}, sessionId);
  return new BrowserSession(cdp, browserContextId, targetId, sessionId);
}

function startApiProcess(apiPort, webOrigin, runtimeDatabaseUrl) {
  const proc = spawn("uv", ["run", "--locked", "python", path.join(__dirname, "e2e_api_runner.py")], {
    cwd: BACKEND_DIR,
    env: {
      ...process.env,
      PYTHONPATH: BACKEND_DIR,
      E2E_API_PORT: String(apiPort),
      DATABASE_URL: runtimeDatabaseUrl,
      BROWSER_ORIGIN: webOrigin,
    },
    stdio: ["ignore", "pipe", "pipe"],
  });
  proc.stderr.on("data", (chunk) => {
    if (process.env.E2E_DEBUG) process.stderr.write(`[api] ${chunk}`);
  });
  return proc;
}

async function stopProcess(proc) {
  if (!proc || proc.exitCode !== null) return;
  proc.kill("SIGTERM");
  await new Promise((resolve) => {
    const timer = setTimeout(() => {
      proc.kill("SIGKILL");
      resolve();
    }, 5000);
    proc.once("exit", () => {
      clearTimeout(timer);
      resolve();
    });
  });
}

async function signInSession(session, baseUrl, login, password, expectedPath) {
  await session.goto(baseUrl);
  await session.waitForText("Sign in");
  await session.fill("#login-input", login);
  await session.fill("#password-input", password);
  await session.clickButton("Sign in");
  await session.waitFor(
    `location.pathname.startsWith(${JSON.stringify(expectedPath)})`,
    15000,
    `navigation to ${expectedPath}`,
  );
}

async function main() {
  const chromePath = findChrome();
  const postgresImage = fs
    .readFileSync(path.join(REPO_ROOT, "docker/postgres.Dockerfile"), "utf-8")
    .trim()
    .split(/\s+/)[1];

  const ownerPassword = crypto.randomBytes(24).toString("hex");
  const runtimePassword = crypto.randomBytes(24).toString("hex");
  const demoPasswords = {
    "demo.requester": crypto.randomBytes(18).toString("base64url"),
    "demo.manager": crypto.randomBytes(18).toString("base64url"),
    "demo.support": crypto.randomBytes(18).toString("base64url"),
  };

  let containerId = null;
  let apiProc = null;
  let webProc = null;
  let chromeProc = null;
  let cdp = null;
  const chromeUserDir = fs.mkdtempSync(path.join(os.tmpdir(), "desk-t10-chrome-"));

  try {
    // 1. Start disposable PostgreSQL 17 with pgvector on tmpfs.
    containerId = execFileSync(
      "docker",
      [
        "run",
        "--detach",
        "--rm",
        "--platform",
        "linux/amd64",
        "--publish",
        "127.0.0.1::5432",
        "--tmpfs",
        "/var/lib/postgresql/data",
        "--env",
        "POSTGRES_USER=desk",
        "--env",
        "POSTGRES_PASSWORD",
        postgresImage,
      ],
      { env: { ...process.env, POSTGRES_PASSWORD: ownerPassword }, encoding: "utf-8" },
    ).trim();

    const pgAddress = execFileSync("docker", ["port", containerId, "5432/tcp"], {
      encoding: "utf-8",
    }).trim();
    const pgPort = pgAddress.split(":").pop();
    const runtimeDatabaseUrl = `postgresql://desk_runtime:${runtimePassword}@${pgAddress}/desk`;

    // Initialize migrations, checkpoints, grants, seed data, and temporary demo passwords.
    execFileSync(
      "uv",
      [
        "run",
        "--locked",
        "python",
        "-c",
        `
import os, time, psycopg
from app.db.initialize import InitSettings, initialize
from app.db.seed import seed
from app.db.demo_password import set_password

settings = InitSettings()
for _ in range(60):
    try:
        with settings.connect():
            break
    except psycopg.OperationalError:
        time.sleep(0.5)
else:
    raise SystemExit("Postgres did not start")

initialize(settings)
seed(settings)
for login, env_key in (
    ("demo.requester", "PW_REQ"),
    ("demo.manager", "PW_MGR"),
    ("demo.support", "PW_SUP"),
):
    set_password(settings, login, os.environ[env_key])
`,
      ],
      {
        cwd: BACKEND_DIR,
        env: {
          ...process.env,
          PYTHONPATH: BACKEND_DIR,
          PGHOST: "127.0.0.1",
          PGPORT: pgPort,
          PGDATABASE: "desk",
          PGUSER: "desk",
          PGPASSWORD: ownerPassword,
          PGSSLMODE: "disable",
          RUNTIME_DATABASE_URL: runtimeDatabaseUrl,
          PW_REQ: demoPasswords["demo.requester"],
          PW_MGR: demoPasswords["demo.manager"],
          PW_SUP: demoPasswords["demo.support"],
        },
        stdio: "pipe",
      },
    );

    // 2. Start mocked-LLM FastAPI and Next.js production server on loopback ports.
    const apiPort = await getFreePort();
    const webPort = await getFreePort();
    const webOrigin = `http://127.0.0.1:${webPort}`;

    apiProc = startApiProcess(apiPort, webOrigin, runtimeDatabaseUrl);
    await waitForHttp(`http://127.0.0.1:${apiPort}/api/health/ready`);

    // Next.js bakes rewrites from API_ORIGIN into routes-manifest at build time.
    execFileSync(path.join(FRONTEND_DIR, "node_modules/.bin/next"), ["build"], {
      cwd: FRONTEND_DIR,
      env: {
        ...process.env,
        API_ORIGIN: `http://127.0.0.1:${apiPort}`,
        NEXT_TELEMETRY_DISABLED: "1",
      },
      stdio: "pipe",
    });

    webProc = spawn(
      path.join(FRONTEND_DIR, "node_modules/.bin/next"),
      ["start", "-H", "127.0.0.1", "-p", String(webPort)],
      {
        cwd: FRONTEND_DIR,
        env: {
          ...process.env,
          API_ORIGIN: `http://127.0.0.1:${apiPort}`,
          NEXT_TELEMETRY_DISABLED: "1",
        },
        stdio: ["ignore", "pipe", "pipe"],
      },
    );
    await waitForHttp(`${webOrigin}/health`);
    await waitForHttp(`${webOrigin}/api/health/ready`);

    // 3. Start headless Chrome and open 3 isolated browser sessions.
    const debugPort = await getFreePort();
    chromeProc = spawn(
      chromePath,
      [
        "--headless=new",
        "--disable-gpu",
        "--no-first-run",
        "--no-default-browser-check",
        `--remote-debugging-port=${debugPort}`,
        `--user-data-dir=${chromeUserDir}`,
        "about:blank",
      ],
      { stdio: ["ignore", "pipe", "pipe"] },
    );
    await waitForHttp(`http://127.0.0.1:${debugPort}/json/version`);
    const versionInfo = await (await fetch(`http://127.0.0.1:${debugPort}/json/version`)).json();

    cdp = new CDPClient(versionInfo.webSocketDebuggerUrl);
    await cdp.connect();

    const reqSession = await createSession(cdp);
    const mgrSession = await createSession(cdp);
    const supSession = await createSession(cdp);

    // 4. Sign in all three distinct sessions and check role-derived navigation.
    await signInSession(reqSession, webOrigin, "demo.requester", demoPasswords["demo.requester"], "/requests");
    assert.deepEqual(await reqSession.navLinks(), ["Requests"]);

    // Verify session restoration on reload and absence of credentials in Web Storage.
    await reqSession.reload();
    await reqSession.waitForText("Requester Workspace");
    const storageCount = await reqSession.eval("localStorage.length + sessionStorage.length");
    assert.equal(storageCount, 0, "Expected zero items in localStorage/sessionStorage");

    await signInSession(mgrSession, webOrigin, "demo.manager", demoPasswords["demo.manager"], "/approvals");
    assert.deepEqual(await mgrSession.navLinks(), ["Approvals"]);

    await signInSession(supSession, webOrigin, "demo.support", demoPasswords["demo.support"], "/support");
    assert.deepEqual(await supSession.navLinks(), ["IT Support"]);

    // Verify actors cannot open unauthorized workspaces.
    await mgrSession.goto(`${webOrigin}/requests`);
    await mgrSession.waitForText("Workspace unavailable");
    await supSession.goto(`${webOrigin}/approvals`);
    await supSession.waitForText("Workspace unavailable");
    await mgrSession.goto(`${webOrigin}/approvals`);
    await supSession.goto(`${webOrigin}/support`);

    // Verify Finding 6: requester section navigation uses accessible URL-backed links, not incomplete ARIA tabs.
    const requesterNavCheck = await reqSession.eval(`(() => {
      const nav = document.querySelector('nav[aria-label="Requester sections"]');
      if (!nav) return { ok: false, reason: 'missing nav' };
      const links = Array.from(nav.querySelectorAll('a'));
      const tablists = document.querySelectorAll('[role="tablist"], [role="tab"]').length;
      return {
        ok: links.length === 2 && tablists === 0 && links[0].getAttribute('aria-current') === 'page',
        labels: links.map((l) => l.innerText.trim()),
        tablists,
      };
    })()`);
    assert.equal(requesterNavCheck.ok, true, `Unexpected requester nav: ${JSON.stringify(requesterNavCheck)}`);

    // 5. Requester multi-turn equipment intake, clarification, preview, and confirmation.
    await reqSession.clickButton("New Request");
    await reqSession.waitForDraftVersion(0);
    const convUrl = await reqSession.currentUrl();
    assert.match(convUrl, /\/requests\?conversation=/);

    await reqSession.fill("#intake-message-input", "I need a headset for customer calls");
    await reqSession.clickButton("Send");
    await reqSession.waitForText("Quantity (1–5)");
    await reqSession.waitForDraftVersion(1);

    await reqSession.fill("#intake-message-input", "1 headset please, our team is blocked");
    await reqSession.clickButton("Send");
    await reqSession.waitForText("Ready to submit");
    await reqSession.waitForText("P2");
    await reqSession.waitForText("First response within 4 hours");
    await reqSession.waitForText("Final outcome within 24 hours");

    // Edit draft once and verify preview updates cleanly, then confirm.
    await reqSession.clickButton("Edit details");
    await reqSession.fill("#edit-draft-input", "1 headset for daily customer calls, our team is blocked");
    await reqSession.clickButton("Update request");
    await reqSession.waitForText("Ready to submit");
    await reqSession.waitForDraftVersion(4);

    await reqSession.clickButton("Confirm and submit");
    await reqSession.waitForText("Submitted ticket");

    // Reload conversation and confirm persisted conversation-to-ticket link survives reload.
    await reqSession.reload();
    await reqSession.waitForText("Submitted ticket");
    await reqSession.clickLink("Open ticket");
    await reqSession.waitFor("location.pathname.startsWith('/tickets/')", 15000, "ticket detail route");
    const ticketUrl = await reqSession.currentUrl();
    const ticketId = new URL(ticketUrl).pathname.split("/").pop();
    await reqSession.waitForText("Pending approval");
    await reqSession.waitForText("P2");
    await reqSession.waitForText("No assets allocated yet.");

    // Unauthorized access check: Support User cannot view unassigned Pending approval ticket.
    await supSession.goto(`${webOrigin}/tickets/${ticketId}?view=support`);
    await supSession.waitForText("Ticket not found or not accessible");
    await supSession.goto(`${webOrigin}/support`);

    // 6. Verify Finding 4: Approver opening bare /tickets/{ticketId} routes cleanly to /approvals/{approvalId} without crashing.
    await mgrSession.goto(`${webOrigin}/tickets/${ticketId}`);
    await mgrSession.waitFor("location.pathname.startsWith('/approvals/')", 15000, "approval redirect from bare ticket URL");
    const approvalUrl = await mgrSession.currentUrl();
    const approvalId = new URL(approvalUrl).pathname.split("/").pop();
    const approvalText = await mgrSession.bodyText();
    assert.ok(approvalText.includes("Demo Requester"));
    assert.ok(approvalText.includes("customer calls"));
    assert.ok(!approvalText.includes("Status Timeline"), "Approval projection must not render ticket timeline");
    assert.ok(!approvalText.includes("I need a headset for customer calls"), "Chat transcript must not leak");

    // Verify Finding 5: On 409 conflict + failed refresh (503), UI preserves refresh error, disables stale actions, and offers Retry loading.
    await mgrSession.eval(`(() => {
      window.__origFetch = window.fetch.bind(window);
      let decisionFailed = false;
      window.fetch = async (input, init) => {
        const url = typeof input === 'string' ? input : input.url;
        if (url.includes('/api/approvals/${approvalId}/decision') && !decisionFailed) {
          decisionFailed = true;
          return new Response(JSON.stringify({ detail: 'Conflicting state' }), {
            status: 409,
            headers: { 'content-type': 'application/json' },
          });
        }
        if (decisionFailed && url.includes('/api/approvals/${approvalId}') && (!init || !init.method || init.method === 'GET')) {
          return new Response(JSON.stringify({ detail: 'Service unavailable' }), {
            status: 503,
            headers: { 'content-type': 'application/json' },
          });
        }
        return window.__origFetch(input, init);
      };
    })()`);
    await mgrSession.clickButton("Approve request");
    await mgrSession.waitForText("The service is temporarily unavailable. Retry shortly.");
    const conflictErrorBody = await mgrSession.bodyText();
    assert.ok(
      !conflictErrorBody.includes("The latest revision details have been loaded."),
      "Must not claim latest revision loaded when refresh failed",
    );
    assert.ok(
      !conflictErrorBody.includes("Decision note (required for rejection)"),
      "Stale approval form must be hidden when refresh fails",
    );
    await mgrSession.eval("window.fetch = window.__origFetch; delete window.__origFetch;");
    await mgrSession.clickButton("Retry loading");
    await mgrSession.waitForText("Request Revision 1");

    // Approver reviews from queue as well and approves cleanly.
    await mgrSession.goto(`${webOrigin}/approvals`);
    await mgrSession.waitForText("Demo Requester");
    await mgrSession.waitForText("1 × headset");
    await mgrSession.clickLink("Review");
    await mgrSession.waitFor("location.pathname.startsWith('/approvals/')", 15000, "approval detail");

    // Requester cannot access the approval endpoint even with the exact approval ID.
    const reqApprovalStatus = await reqSession.eval(
      `fetch('/api/approvals/${approvalId}', { credentials: 'same-origin' }).then((r) => r.status)`,
    );
    assert.equal(reqApprovalStatus, 404);

    await mgrSession.clickButton("Approve request");
    await mgrSession.waitForText("Request approved and handed off for fulfillment.");
    await mgrSession.waitForText("Decision recorded (Approved)");

    // 7. RESTART THE API PROCESS MID-WORKFLOW and verify persistence & session survival.
    await stopProcess(apiProc);
    apiProc = startApiProcess(apiPort, webOrigin, runtimeDatabaseUrl);
    await waitForHttp(`http://127.0.0.1:${apiPort}/api/health/ready`);

    // 8. Support User reloads after API restart, starts, and completes equipment fulfillment.
    await supSession.reload();
    await supSession.waitForText("Approved");
    await supSession.clickLink("Open");
    await supSession.waitForText("Start fulfillment");

    await supSession.clickButton("Start fulfillment");
    await supSession.waitForText("In progress");
    await supSession.waitForText("Allocate and fulfill");

    await supSession.clickButton("Allocate and fulfill");
    await supSession.waitForText("Fulfilled");
    await supSession.waitForText("DEMO-HEADSET-001");
    const supDetailText = await supSession.bodyText();
    for (const expected of [
      "Ticket created",
      "Approval requested",
      "Approved",
      "Assigned to IT Support",
      "Fulfillment started",
      "Fulfillment attempted",
      "Fulfilled",
      "DEMO-HEADSET-001",
    ]) {
      assert.ok(supDetailText.includes(expected), `Missing timeline/asset text: ${expected}`);
    }

    // 9. Requester reloads ticket after API restart and sees Fulfilled + persisted DEMO-HEADSET-001.
    await reqSession.reload();
    await reqSession.waitForText("Fulfilled");
    await reqSession.waitForText("DEMO-HEADSET-001");
    const reqDetailText = await reqSession.bodyText();
    assert.ok(!reqDetailText.includes("Fulfillment Actions"), "Requester must not see support actions");

    // 10. Second request verifies insufficient inventory -> Needs attention (0 stock remaining).
    await reqSession.goto(`${webOrigin}/requests`);
    await reqSession.clickButton("New Request");
    await reqSession.waitForDraftVersion(0);
    await reqSession.fill("#intake-message-input", "I need 1 headset for customer calls");
    await reqSession.clickButton("Send");
    await reqSession.waitForText("Ready to submit");
    await reqSession.clickButton("Confirm and submit");
    await reqSession.waitForText("Submitted ticket");

    await mgrSession.goto(`${webOrigin}/approvals`);
    await mgrSession.waitForText("1 × headset");
    await mgrSession.clickLink("Review");
    await mgrSession.clickButton("Approve request");
    await mgrSession.waitForText("Request approved");

    await supSession.goto(`${webOrigin}/support`);
    await supSession.waitForText("Approved");
    await supSession.clickLink("Open");
    await supSession.clickButton("Start fulfillment");
    await supSession.waitForText("Allocate and fulfill");
    await supSession.clickButton("Allocate and fulfill");
    await supSession.waitForText("Needs attention");
    await supSession.waitForText("Insufficient inventory");
    await supSession.waitForText("No assets allocated yet.");

    // 11. Verify Finding 1 (delayed out-of-order conversation switch) and Finding 3 (stale draft after replay).
    await reqSession.goto(`${webOrigin}/requests`);
    await reqSession.clickButton("New Request");
    await reqSession.waitForDraftVersion(0);
    const convAId = new URL(await reqSession.currentUrl()).searchParams.get("conversation");
    await reqSession.fill("#intake-message-input", "I need 1 headset for customer calls");
    await reqSession.clickButton("Send");
    await reqSession.waitForText("Ready to submit");

    // Create Conversation B (empty collecting draft v0).
    await reqSession.clickButton("New Request");
    await reqSession.waitForDraftVersion(0);
    const convBId = new URL(await reqSession.currentUrl()).searchParams.get("conversation");
    assert.notEqual(convAId, convBId);

    // Delay GET /api/conversations/{convAId}, switch to A then immediately back to B.
    await reqSession.eval(`(() => {
      window.__origFetch = window.fetch.bind(window);
      window.fetch = async (input, init) => {
        const url = typeof input === 'string' ? input : input.url;
        if (url.includes('/api/conversations/${convAId}') && (!init || !init.method || init.method === 'GET')) {
          await new Promise((r) => setTimeout(r, 500));
        }
        return window.__origFetch(input, init);
      };
    })()`);
    await reqSession.eval(`(() => {
      const buttons = Array.from(document.querySelectorAll('.conv-item-btn'));
      const btnA = buttons.find((b) => b.innerText.includes(${JSON.stringify(convAId.slice(0, 8))}));
      const btnB = buttons.find((b) => b.innerText.includes(${JSON.stringify(convBId.slice(0, 8))}));
      btnA.click();
      setTimeout(() => btnB.click(), 60);
    })()`);
    await new Promise((r) => setTimeout(r, 800));
    await reqSession.eval("window.fetch = window.__origFetch; delete window.__origFetch;");
    const afterRaceText = await reqSession.bodyText();
    assert.ok(afterRaceText.includes(`Conversation #${convBId.slice(0, 8)}`), "Out-of-order response overwrote selected conversation");
    assert.ok(!afterRaceText.includes("Confirm and submit"), "Stale confirm button from Conversation A leaked into Conversation B");

    // Verify reselecting the current conversation while its detail load is pending is a no-op (never stuck loading),
    // and that a failed load still supports retry.
    await reqSession.eval(`(() => {
      window.__origFetch = window.fetch.bind(window);
      window.__convAGetCount = 0;
      let failConvBOnce = true;
      window.fetch = async (input, init) => {
        const url = typeof input === 'string' ? input : input.url;
        if (url.includes('/api/conversations/${convAId}') && (!init || !init.method || init.method === 'GET')) {
          window.__convAGetCount += 1;
          await new Promise((r) => setTimeout(r, 400));
        }
        if (url.includes('/api/conversations/${convBId}') && (!init || !init.method || init.method === 'GET') && failConvBOnce) {
          failConvBOnce = false;
          return new Response(JSON.stringify({ detail: 'Simulated temporary failure' }), {
            status: 503,
            headers: { 'content-type': 'application/json' },
          });
        }
        return window.__origFetch(input, init);
      };
    })()`);
    await reqSession.eval(`(() => {
      const buttons = Array.from(document.querySelectorAll('.conv-item-btn'));
      const btnA = buttons.find((b) => b.innerText.includes(${JSON.stringify(convAId.slice(0, 8))}));
      btnA.click();
      setTimeout(() => btnA.click(), 80);
    })()`);
    await reqSession.waitForText("Ready to submit");
    const afterReselectText = await reqSession.bodyText();
    assert.ok(afterReselectText.includes(`Conversation #${convAId.slice(0, 8)}`), "Reselecting pending conversation must render Conversation A");
    assert.ok(!afterReselectText.includes("Loading conversation..."), "Reselecting pending conversation must not stay stuck loading");
    assert.equal(await reqSession.eval("window.__convAGetCount"), 1, "Reselecting pending conversation must preserve the single in-flight request");

    // Switch to Conversation B (first load fails with 503), then verify Retry loading recovers.
    await reqSession.eval(`(() => {
      const buttons = Array.from(document.querySelectorAll('.conv-item-btn'));
      const btnB = buttons.find((b) => b.innerText.includes(${JSON.stringify(convBId.slice(0, 8))}));
      btnB.click();
    })()`);
    await reqSession.waitForText("Unable to display this conversation.");
    await reqSession.clickButton("Retry loading");
    await reqSession.waitForDraftVersion(0);
    const recoveredBText = await reqSession.bodyText();
    assert.ok(recoveredBText.includes(`Conversation #${convBId.slice(0, 8)}`), "Retry loading must recover Conversation B");
    await reqSession.eval("window.fetch = window.__origFetch; delete window.__origFetch; delete window.__convAGetCount;");

    // Verify Finding 3: Lost response on turn 1, concurrent edit advances draft to v3 (qty 2), retry of turn 1 refreshes to authoritative v3.
    await reqSession.eval(`(() => {
      window.__origFetch = window.fetch.bind(window);
      window.__turnIds = [];
      let droppedOnce = false;
      window.fetch = async (input, init) => {
        const url = typeof input === 'string' ? input : input.url;
        if (url.includes('/api/conversations/${convBId}/turns') && init && init.method === 'POST') {
          const parsed = JSON.parse(init.body);
          window.__turnIds.push(parsed.turn_id);
          const res = await window.__origFetch(input, init);
          if (!droppedOnce) {
            droppedOnce = true;
            // Advance conversation via a second turn (edit to 2 headsets) behind the scenes,
            // then throw a simulated lost-response network error so the UI retries turn 1.
            const me = await (await window.__origFetch('/api/auth/me', { credentials: 'same-origin' })).json();
            await window.__origFetch('/api/conversations/${convBId}/turns', {
              method: 'POST',
              credentials: 'same-origin',
              headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': me.csrf_token },
              body: JSON.stringify({
                turn_id: crypto.randomUUID(),
                draft_version: 1,
                phase: 'ready_to_submit',
                action: 'edit',
                text: 'Change to 2 headsets for customer calls',
              }),
            });
            throw new TypeError('Simulated lost response');
          }
          return res;
        }
        return window.__origFetch(input, init);
      };
    })()`);
    await reqSession.fill("#intake-message-input", "I need 1 headset for customer calls");
    await reqSession.clickButton("Send");
    await reqSession.waitForText("The service is temporarily unavailable. Retry shortly.");
    // Retrying with the same input reuses turn_id, hits backend replay (v1 qty=1), and refreshes to authoritative v3 qty=2.
    await reqSession.clickButton("Send");
    await reqSession.waitForDraftVersion(3);
    const replayTurnIds = await reqSession.eval("window.__turnIds");
    assert.equal(replayTurnIds.length, 2);
    assert.equal(replayTurnIds[0], replayTurnIds[1], "Retry must preserve original turn_id");
    const previewQuantity = await reqSession.eval(`(() => {
      const aside = document.querySelector('aside[aria-label="Request Draft"]');
      if (!aside) return null;
      const dts = Array.from(aside.querySelectorAll('dt'));
      const qtyDt = dts.find((dt) => dt.innerText.trim() === 'Quantity');
      return qtyDt?.nextElementSibling?.innerText?.trim() ?? null;
    })()`);
    assert.equal(previewQuantity, "2", "Authoritative draft quantity 2 must be displayed after replay");
    await reqSession.eval("window.fetch = window.__origFetch; delete window.__origFetch; delete window.__turnIds;");

    // 12. Draft cancellation flow.
    await reqSession.clickButton("New Request");
    await reqSession.waitForDraftVersion(0);
    await reqSession.clickButton("Cancel request");
    await reqSession.waitForText("Closed");

    // 13. Verify Finding 2: Uncertain logout hides private content and provides retry; retry confirms revocation.
    // 13a. Failure BEFORE logout reaches backend: stays uncertain, hides workspace, then retry succeeds.
    await reqSession.eval(`(() => {
      window.__origFetch = window.fetch.bind(window);
      let blockOnce = true;
      window.fetch = async (input, init) => {
        const url = typeof input === 'string' ? input : input.url;
        if (url === '/api/auth/logout' && blockOnce) {
          blockOnce = false;
          throw new TypeError('Simulated pre-backend logout failure');
        }
        return window.__origFetch(input, init);
      };
    })()`);
    await reqSession.clickButton("Sign out");
    await reqSession.waitForText("Sign-out unconfirmed");
    const uncertainText = await reqSession.bodyText();
    assert.ok(!uncertainText.includes("Requester Workspace"), "Private content must be hidden while logout is uncertain");
    assert.ok(uncertainText.includes("your session is still active"), "Should report active session after pre-backend failure");
    await reqSession.eval("window.fetch = window.__origFetch; delete window.__origFetch;");
    await reqSession.clickButton("Retry sign-out");
    await reqSession.waitForText("Sign in");

    // 13b. Failure AFTER logout reaches backend (lost response): probe confirms 401 and completes sign-out.
    await signInSession(reqSession, webOrigin, "demo.requester", demoPasswords["demo.requester"], "/requests");
    await reqSession.eval(`(() => {
      window.__origFetch = window.fetch.bind(window);
      window.fetch = async (input, init) => {
        const url = typeof input === 'string' ? input : input.url;
        if (url === '/api/auth/logout') {
          await window.__origFetch(input, init);
          throw new TypeError('Simulated lost logout response after revocation');
        }
        return window.__origFetch(input, init);
      };
    })()`);
    await reqSession.clickButton("Sign out");
    await reqSession.waitForText("Sign in");
    await reqSession.eval("window.fetch = window.__origFetch; delete window.__origFetch;");

    console.log("PASS: T10 three-session browser equipment workflow + all 6 review regression checks.");
  } finally {
    cdp?.close();
    await stopProcess(chromeProc);
    await stopProcess(webProc);
    await stopProcess(apiProc);
    fs.rmSync(chromeUserDir, { recursive: true, force: true });
    if (containerId) {
      execFileSync("docker", ["rm", "-f", containerId], { stdio: "ignore" });
    }
  }
}

main().catch((error) => {
  console.error(error);
  process.exit(1);
});
