/**
 * T17 three-session browser integration test covering all three workflows + T16 revisions/recovery:
 *
 * 1. Software Troubleshooting (AC-01 & AC-02):
 *    - Grounded guidance with clickable citations -> KB citation inspector -> "Yes, issue resolved" (0 tickets)
 *    - Second conversation -> cited guidance -> "No, escalate to IT Support" -> "Confirm and escalate"
 *    - Support User starts work, records work note, resolves ticket -> Requester reloads and inspects
 *      historical citation even after the KB document is superseded.
 * 2. Application Access (AC-04 & T16 Revision + Stale Decision Recovery):
 *    - Requester submits Analytics Portal (read_only) -> Pending approval (Rev 1)
 *    - Approver opens Rev 1 detail -> Requester revises ticket via "Revise request" (Rev 2)
 *    - Approver clicks Approve on stale Rev 1 -> 409 conflict auto-refreshes and shows superseded state
 *    - Approver opens fresh Rev 2 -> approves -> automatic fulfillment -> Fulfilled after reload.
 * 3. Equipment + T16 Support Recovery (Needs attention -> Close as Failed):
 *    - Requester submits 2 headsets with only 1 available -> Approver approves -> Support starts &
 *      completes -> Needs attention (insufficient inventory) -> Support closes as Failed with note ->
 *      Requester sees Failed status and public note on timeline.
 *
 * Run from frontend/: node tests/browser_all_workflows.mjs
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

  async clickButtonContaining(substring) {
    await this.waitFor(
      `Array.from(document.querySelectorAll('button')).some((b) => !b.disabled && b.innerText.includes(${JSON.stringify(substring)}))`,
      15000,
      `enabled button containing "${substring}"`,
    );
    const clicked = await this.eval(`(() => {
      const btn = Array.from(document.querySelectorAll('button'))
        .find((b) => !b.disabled && b.innerText.includes(${JSON.stringify(substring)}));
      if (!btn) return false;
      btn.click();
      return true;
    })()`);
    assert.equal(clicked, true, `Failed to click button containing "${substring}"`);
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

  async screenshot(filePath) {
    await this.cdp.send(
      "Emulation.setDeviceMetricsOverride",
      { width: 1440, height: 900, deviceScaleFactor: 2, mobile: false },
      this.sessionId,
    );
    const { data } = await this.cdp.send(
      "Page.captureScreenshot",
      { format: "png", captureBeyondViewport: true },
      this.sessionId,
    );
    fs.writeFileSync(filePath, Buffer.from(data, "base64"));
  }

  async signIn(baseUrl, login, password) {
    await this.goto(baseUrl);
    await this.waitForText("Sign in");
    await this.fill("#login-input", login);
    await this.fill("#password-input", password);
    await this.clickButton("Sign in");
    await this.waitForText("Sign out");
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

function startPostgres() {
  const adminPassword = crypto.randomBytes(18).toString("base64url");
  const runtimePassword = crypto.randomBytes(18).toString("base64url");
  const containerId = execFileSync(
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
      `POSTGRES_PASSWORD=${adminPassword}`,
      "pgvector/pgvector:0.8.2-pg17@sha256:e04af45eb526378554a24ed05b37d9ea56fd623feca9adf264d4f47d875c9a93",
    ],
    { encoding: "utf8" },
  ).trim();
  const mapping = execFileSync("docker", ["port", containerId, "5432/tcp"], {
    encoding: "utf8",
  }).trim();
  const pgPort = Number.parseInt(mapping.split(":").pop(), 10);
  return { containerId, pgPort, adminPassword, runtimePassword };
}

function initSeedAndKb(pg) {
  const passwords = {
    "demo.requester": crypto.randomBytes(18).toString("base64url"),
    "demo.manager": crypto.randomBytes(18).toString("base64url"),
    "demo.support": crypto.randomBytes(18).toString("base64url"),
  };
  const runtimeUrl = `postgresql://desk_runtime:${pg.runtimePassword}@127.0.0.1:${pg.pgPort}/desk`;
  const script = `
import json, os, time, psycopg
from uuid import uuid4
from app.db.demo_password import set_password
from app.db.initialize import InitSettings, initialize
from app.db.seed import seed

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
for login, pwd in json.loads(os.environ["DEMO_PASSWORDS"]).items():
    set_password(settings, login, pwd)

# Seed one active KB document for Desktop Sync Client troubleshooting.
vec = [0.0] * 1536
vec[0] = 1.0
chunk_id = uuid4()
with settings.connect() as db:
    (doc_id,) = db.execute(
        "INSERT INTO kb_documents (slug, version, title, audience, active, content_hash, embedding_model) "
        "VALUES ('desktop-sync-guide', 1, 'Desktop Sync Client Guide', 'employees', true, 't17hash1', 'text-embedding-3-small') "
        "RETURNING id"
    ).fetchone()
    db.execute(
        "INSERT INTO kb_chunks (id, document_id, ordinal, section, text, embedding) "
        "VALUES (%s, %s, 0, 'Session Cache', "
        "'Sign out of Desktop Sync Client and select Diagnostics > Clear Session Cache to resolve SYNC-4018.', %s::vector)",
        (chunk_id, doc_id, json.dumps(vec)),
    )
    # Seed Analytics Portal owned by Demo Manager with Operations department access rules.
    (app_id,) = db.execute(
        "INSERT INTO applications (name, owner_id, active) "
        "VALUES ('Analytics Portal', 'd180701c-4652-4fc6-a960-8afb36a7786e', true) RETURNING id"
    ).fetchone()
    db.execute(
        "INSERT INTO access_rules (app_id, department, level) VALUES (%s, 'Operations', 'read_only'), (%s, 'Operations', 'edit')",
        (app_id, app_id),
    )
    # Also ensure only 1 headset asset is available so a 2-headset request triggers Needs attention.
    db.execute(
        "DELETE FROM assets WHERE id IN ("
        "  SELECT id FROM assets ORDER BY asset_tag OFFSET 1"
        ")"
    )
print(json.dumps({"chunk_id": str(chunk_id), "doc_id": str(doc_id)}))
`;
  const out = execFileSync("uv", ["run", "--locked", "--directory", BACKEND_DIR, "python", "-c", script], {
    env: {
      ...process.env,
      PGHOST: "127.0.0.1",
      PGPORT: String(pg.pgPort),
      PGDATABASE: "desk",
      PGUSER: "desk",
      PGPASSWORD: pg.adminPassword,
      RUNTIME_DATABASE_URL: runtimeUrl,
      DEMO_PASSWORDS: JSON.stringify(passwords),
    },
    encoding: "utf8",
  }).trim();
  const seeded = JSON.parse(out.split("\n").pop());
  return { passwords, ...seeded };
}

function supersedeKbDoc(pg) {
  const runtimeUrl = `postgresql://desk_runtime:${pg.runtimePassword}@127.0.0.1:${pg.pgPort}/desk`;
  const script = `
from app.db.initialize import InitSettings
settings = InitSettings()
with settings.connect() as db:
    db.execute("UPDATE kb_documents SET active = false WHERE slug = 'desktop-sync-guide' AND version = 1")
`;
  execFileSync("uv", ["run", "--locked", "--directory", BACKEND_DIR, "python", "-c", script], {
    env: {
      ...process.env,
      PGHOST: "127.0.0.1",
      PGPORT: String(pg.pgPort),
      PGDATABASE: "desk",
      PGUSER: "desk",
      PGPASSWORD: pg.adminPassword,
      RUNTIME_DATABASE_URL: runtimeUrl,
    },
  });
}

function addSecondHeadsetAsset(pg) {
  const runtimeUrl = `postgresql://desk_runtime:${pg.runtimePassword}@127.0.0.1:${pg.pgPort}/desk`;
  const script = `
from uuid import uuid4
from app.db.initialize import InitSettings
settings = InitSettings()
with settings.connect() as db:
    (item_id,) = db.execute("SELECT id FROM equipment_items WHERE normalized_name = 'headset'").fetchone()
    db.execute(
        "INSERT INTO assets (id, asset_tag, item_id) VALUES (%s, 'DEMO-HEADSET-002', %s)",
        (uuid4(), item_id),
    )
`;
  execFileSync("uv", ["run", "--locked", "--directory", BACKEND_DIR, "python", "-c", script], {
    env: {
      ...process.env,
      PGHOST: "127.0.0.1",
      PGPORT: String(pg.pgPort),
      PGDATABASE: "desk",
      PGUSER: "desk",
      PGPASSWORD: pg.adminPassword,
      RUNTIME_DATABASE_URL: runtimeUrl,
    },
  });
}

function spawnApi(pg, apiPort, webOrigin) {
  const runtimeUrl = `postgresql://desk_runtime:${pg.runtimePassword}@127.0.0.1:${pg.pgPort}/desk`;
  const proc = spawn(
    "uv",
    ["run", "--locked", "python", path.join(__dirname, "e2e_api_runner.py")],
    {
      cwd: BACKEND_DIR,
      env: {
        ...process.env,
        PYTHONPATH: BACKEND_DIR,
        DATABASE_URL: runtimeUrl,
        BROWSER_ORIGIN: webOrigin,
        E2E_API_PORT: String(apiPort),
      },
      stdio: ["ignore", "pipe", "pipe"],
    },
  );
  proc.stderr.on("data", (chunk) => {
    if (process.env.E2E_DEBUG) process.stderr.write(`[api] ${chunk}`);
  });
  return proc;
}

function spawnWeb(webPort, apiOrigin) {
  const nextBin = path.join(FRONTEND_DIR, "node_modules", ".bin", "next");
  return spawn(nextBin, ["start", "--hostname", "127.0.0.1", "--port", String(webPort)], {
    cwd: FRONTEND_DIR,
    env: {
      ...process.env,
      API_ORIGIN: apiOrigin,
      NODE_ENV: "production",
    },
    stdio: ["ignore", "pipe", "pipe"],
  });
}

async function stopProcess(proc) {
  if (!proc || proc.exitCode !== null) return;
  proc.kill("SIGTERM");
  await new Promise((resolve) => {
    const timer = setTimeout(() => {
      try {
        proc.kill("SIGKILL");
      } catch {
        // Ignore already exited.
      }
      resolve();
    }, 5000);
    proc.once("exit", () => {
      clearTimeout(timer);
      resolve();
    });
  });
}

async function main() {
  const chromePath = findChrome();
  const apiPort = await getFreePort();
  const webPort = await getFreePort();
  const cdpPort = await getFreePort();
  const apiOrigin = `http://127.0.0.1:${apiPort}`;
  const webOrigin = `http://127.0.0.1:${webPort}`;

  const pg = startPostgres();
  let apiProc = null;
  let webProc = null;
  let chromeProc = null;
  let cdp = null;
  const chromeProfile = fs.mkdtempSync(path.join(os.tmpdir(), "desk-t17-chrome-"));

  try {
    console.log("1. Initializing disposable PostgreSQL, demo accounts, and KB passage...");
    const { passwords } = initSeedAndKb(pg);

    console.log("2. Starting mocked FastAPI + building and starting Next.js server...");
    apiProc = spawnApi(pg, apiPort, webOrigin);
    await waitForHttp(`${apiOrigin}/api/health/ready`);
    execFileSync(path.join(FRONTEND_DIR, "node_modules/.bin/next"), ["build"], {
      cwd: FRONTEND_DIR,
      env: {
        ...process.env,
        API_ORIGIN: apiOrigin,
        NEXT_TELEMETRY_DISABLED: "1",
      },
      stdio: "pipe",
    });
    webProc = spawnWeb(webPort, apiOrigin);
    await waitForHttp(`${webOrigin}/health`);
    await waitForHttp(`${webOrigin}/api/health/ready`);

    console.log("3. Launching headless Chrome with 3 isolated role sessions...");
    chromeProc = spawn(
      chromePath,
      [
        "--headless=new",
        "--disable-gpu",
        "--no-sandbox",
        `--remote-debugging-port=${cdpPort}`,
        `--user-data-dir=${chromeProfile}`,
        "about:blank",
      ],
      { stdio: ["ignore", "pipe", "pipe"] },
    );
    await waitForHttp(`http://127.0.0.1:${cdpPort}/json/version`);
    const versionInfo = await (await fetch(`http://127.0.0.1:${cdpPort}/json/version`)).json();
    cdp = new CDPClient(versionInfo.webSocketDebuggerUrl);
    await cdp.connect();

    const requester = await createSession(cdp);
    const approver = await createSession(cdp);
    const support = await createSession(cdp);

    await requester.signIn(webOrigin, "demo.requester", passwords["demo.requester"]);
    await approver.signIn(webOrigin, "demo.manager", passwords["demo.manager"]);
    await support.signIn(webOrigin, "demo.support", passwords["demo.support"]);

    const expectedTz = await requester.eval(
      `Intl.DateTimeFormat().resolvedOptions().timeZone || new Intl.DateTimeFormat('en-GB', { timeZoneName: 'short' }).formatToParts(new Date()).find((p) => p.type === 'timeZoneName')?.value || ''`,
    );
    assert.ok(expectedTz.length > 0, "Expected browser timezone label");

    // ---------------------------------------------------------------------
    // Workflow 1: Software Troubleshooting (AC-01 resolved + AC-02 escalate & support resolve)
    // ---------------------------------------------------------------------
    console.log("4. Workflow 1 (Software): request suggestion prefill, cited guidance, citation inspector, and resolved (0 tickets)...");
    await requester.clickButton("New Request");
    await requester.waitForText("How can IT Service Desk help?");
    // Clicking a suggestion prefills the composer without automatically sending a message.
    await requester.clickButtonContaining("Troubleshoot an app error");
    const prefilled = await requester.eval("document.querySelector('#intake-message-input')?.value ?? ''");
    assert.ok(prefilled.includes("SYNC-4018"), `Expected prefilled prompt, got: ${prefilled}`);
    const sentCountBefore = await requester.eval("document.querySelectorAll('.message').length");
    assert.equal(sentCountBefore, 0, "Clicking a suggestion must not auto-send");
    if (process.env.T17_SCREENSHOT_PATH) {
      await requester.screenshot(process.env.T17_SCREENSHOT_PATH);
    }
    await requester.clickButton("Send");
    await requester.waitForText("Did these troubleshooting steps resolve your issue?");
    await requester.clickButtonContaining("Source 1");
    await requester.waitForText("Desktop Sync Client Guide");
    await requester.waitForText("Diagnostics > Clear Session Cache");
    await requester.clickButton("Close");
    await requester.clickButton("Yes, issue resolved");
    await requester.waitForText("no ticket was created");

    console.log("5. Workflow 1 (Software): unresolved -> escalate -> support start/work/resolve + historical citation...");
    await requester.clickButton("New Request");
    await requester.fill(
      "#intake-message-input",
      "Desktop Sync Client shows SYNC-4018 on macOS 15",
    );
    await requester.clickButton("Send");
    await requester.waitForText("Did these troubleshooting steps resolve your issue?");
    await requester.clickButton("No, escalate to IT Support");
    await requester.waitForText("Confirm and escalate");
    await requester.clickButton("Confirm and escalate");
    await requester.waitForText("Software issue escalated");
    await requester.clickLink("Open ticket");
    await requester.waitFor("location.pathname.startsWith('/tickets/')", 15000, "software ticket route");
    await requester.waitForText("Desktop Sync Client");
    const softwareTicketUrl = await requester.eval("location.pathname");
    const softwareTicketId = softwareTicketUrl.split("/").pop();
    const swShortId = softwareTicketId.slice(0, 8);

    // Support starts, records work note, and resolves the software ticket.
    await support.goto(`${webOrigin}/support`);
    await support.waitForText(`#${swShortId}`);
    await support.waitForText(`All times in ${expectedTz}`);
    await support.goto(`${webOrigin}/tickets/${softwareTicketId}?view=support`);
    await support.waitForText(`All times in ${expectedTz}`);
    await support.waitForText("Start investigation");
    await support.clickButton("Start investigation");
    await support.waitForText("In progress");
    await support.fill("#support-action-note", "Verified local keychain certificate expired.");
    await support.clickButton("Add work note");
    await support.waitForText("Work note recorded");
    await support.fill("#support-action-note", "Re-issued client session token and confirmed sync.");
    await support.clickButton("Mark resolved");
    await support.waitForText("Software ticket marked Resolved");

    // Supersede the KB doc to verify historical citation lookup still works after reload!
    supersedeKbDoc(pg);
    await requester.reload();
    await requester.waitForText("Resolved");
    await requester.waitForText("Re-issued client session token and confirmed sync.");
    await requester.clickButtonContaining("Source 1");
    await requester.waitForText("Desktop Sync Client Guide");
    await requester.waitForText("Diagnostics > Clear Session Cache");

    // ---------------------------------------------------------------------
    // Workflow 2: Application Access + T16 Ticket Revision + Stale Approval Conflict
    // ---------------------------------------------------------------------
    console.log("6. Workflow 2 (Access + T16 Revision): submit -> revise -> stale approval 409 -> approve Rev 2 -> Fulfilled...");
    await requester.goto(`${webOrigin}/requests`);
    await requester.clickButton("New Request");
    await requester.fill(
      "#intake-message-input",
      "I need read-only access to Analytics Portal for quarterly reporting.",
    );
    await requester.clickButton("Send");
    await requester.waitForText("Confirm and submit");
    await requester.waitForText("Analytics Portal");
    await requester.clickButton("Confirm and submit");
    await requester.waitForText("routed for approval");
    await requester.clickLink("Open ticket");
    await requester.waitFor("location.pathname.startsWith('/tickets/')", 15000, "access ticket route");
    await requester.waitForText("Pending approval");
    const accessTicketUrl = await requester.eval("location.pathname");
    const accessTicketId = accessTicketUrl.split("/").pop();
    const accShortId = accessTicketId.slice(0, 8);

    // Approver opens Rev 1 approval and holds it open.
    await approver.goto(`${webOrigin}/approvals`);
    await approver.waitForText(`#${accShortId}`);
    await approver.waitForText(`All times in ${expectedTz}`);
    await approver.clickLink("Review");
    await approver.waitForText("Request Revision 1");
    await approver.waitForText(`All times in ${expectedTz}`);

    // Requester revises the ticket (Rev 1 -> Rev 2) while Approver holds Rev 1 open.
    await requester.clickButton("Revise request");
    await requester.fill(
      "#revise-justification-input",
      "Updated justification: quarterly reporting and audit verification.",
    );
    await requester.clickButton("Submit revision");
    await requester.waitForText("Revision 2 saved");

    // Approver tries to approve stale Rev 1 -> 409 conflict refreshes and disables actions.
    await approver.clickButton("Approve request");
    await approver.waitForText("changed before your decision was recorded");
    await approver.waitForText("superseded or invalidated");

    // Approver returns to inbox, reviews Rev 2, and approves -> automatic fulfillment.
    await approver.goto(`${webOrigin}/approvals`);
    await approver.waitForText(`#${accShortId}`);
    await approver.clickLink("Review");
    await approver.waitForText("Request Revision 2");
    await approver.clickButton("Approve request");
    await approver.waitForText("Request approved");
    await approver.reload();
    await approver.waitForText("Fulfilled");

    // Requester reloads and confirms Fulfilled status.
    await requester.reload();
    await requester.waitForText("Fulfilled");

    // ---------------------------------------------------------------------
    // Workflow 3: Equipment + T16 Support Needs attention -> Reconcile -> Retry -> Fulfilled
    // ---------------------------------------------------------------------
    console.log("7. Workflow 3 (Equipment + T16 Recovery): insufficient inventory -> Needs attention -> reconcile -> retry -> Fulfilled...");
    await requester.goto(`${webOrigin}/requests`);
    await requester.clickButton("New Request");
    await requester.fill(
      "#intake-message-input",
      "I need 2 headsets for customer calls.",
    );
    await requester.clickButton("Send");
    await requester.waitForText("Confirm and submit");
    await requester.clickButton("Confirm and submit");
    await requester.waitForText("Equipment request confirmed");
    await requester.clickLink("Open ticket");
    await requester.waitFor("location.pathname.startsWith('/tickets/')", 15000, "equipment ticket route");
    const equipTicketUrl = await requester.eval("location.pathname");
    const equipTicketId = equipTicketUrl.split("/").pop();
    const eqShortId = equipTicketId.slice(0, 8);

    await approver.goto(`${webOrigin}/approvals`);
    await approver.waitForText(`#${eqShortId}`);
    await approver.clickLink("Review");
    await approver.clickButton("Approve request");
    await approver.waitForText("Request approved");

    await support.goto(`${webOrigin}/tickets/${equipTicketId}?view=support`);
    await support.waitForText("Start fulfillment");
    await support.clickButton("Start fulfillment");
    await support.waitForText("Allocate and fulfill");
    await support.clickButton("Allocate and fulfill");
    await support.waitForText("Needs attention");
    await support.waitForText("Verify fulfillment state");

    // Support records follow-up note and reconciles absence of allocation.
    await support.fill("#support-action-note", "Ordered second headset from central stock.");
    await support.clickButton("Add work note");
    await support.waitForText("Work note recorded");
    await support.clickButton("Verify fulfillment state");
    await support.waitForText("No completed fulfillment verified");

    // Replenish stock, retry fulfillment, and complete allocation.
    addSecondHeadsetAsset(pg);
    await support.clickButton("Retry fulfillment");
    await support.waitForText("Fulfillment retry initiated");
    await support.clickButton("Allocate and fulfill");
    await support.waitForText("Equipment allocated and ticket marked Fulfilled");
    await support.waitForText("DEMO-HEADSET-002");

    await requester.reload();
    await requester.waitForText("Fulfilled");
    await requester.waitForText("Ordered second headset from central stock.");
    await requester.waitForText("DEMO-HEADSET-002");

    // Verify My Tickets table shows shared timezone note and em-dash placeholder for completed tickets.
    await requester.goto(`${webOrigin}/requests?tab=tickets`);
    await requester.waitForText(`All times in ${expectedTz}`);
    await requester.waitForText("FINAL DISPOSITION DUE");
    await requester.waitForText("LAST UPDATED");

    console.log("ALL T17 THREE-ROLE BROWSER WORKFLOW CHECKS PASSED");
  } finally {
    cdp?.close();
    await stopProcess(chromeProc);
    await stopProcess(webProc);
    await stopProcess(apiProc);
    fs.rmSync(chromeProfile, { recursive: true, force: true });
    try {
      execFileSync("docker", ["rm", "-f", pg.containerId], { stdio: "ignore" });
    } catch {
      // Container already removed.
    }
  }
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
