import { app, BrowserWindow, dialog, ipcMain, session, type IpcMainInvokeEvent } from "electron";
import { existsSync, mkdirSync, readdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import path from "node:path";
import { pathToFileURL } from "node:url";
import type { AppState } from "../src/api/types";
import { request, setSunMode, startSidecar, stopSidecar, view, type Sidecar } from "./sidecar";

// Dev mode exposes the Chromium DevTools protocol on 127.0.0.1 (Chromium's
// default bind) so Playwright can drive the real window, and the sidecar's
// /dev/state. Never in a packaged build. Port 0 lets Chromium pick a free port
// (a fixed 9222 collided with a desktop Chrome) and report it in DevToolsActivePort.
const dev = process.argv.includes("--dev") && !app.isPackaged;
if (dev) app.commandLine.appendSwitch("remote-debugging-port", "0");
else if (app.isPackaged && app.commandLine.hasSwitch("remote-debugging-port")) app.exit(1);

const indexHtml = path.join(__dirname, "index.html");
const indexUrl = pathToFileURL(indexHtml).href;
let sidecar: Sidecar | undefined;
let quitting = false;
let stopping = false;
const logPath = () => path.join(app.getPath("logs"), "sidecar.log");
const sitesDir = () => path.join(app.getPath("userData"), "sites");

// One file per telescope the engine linked and has not since parked and let go of
// (server/scope.py, OPEN). Any left once the engine is gone: say so.
const OPEN = "telescope-open-";
const WHAT_TO_DO =
  "Check that its arm is closed. If it is still moving, let it finish. If it is open in daylight, " +
  "cover it, or turn the whole telescope so that it faces away from the Sun. Do not park it from " +
  "another app while it is uncovered in daylight: that may swing it past the Sun. Once it is " +
  "covered, or after dark, connect to it in terminus and press Park. By day, first press " +
  "“It is in shade…” there.";
let warning = false;

async function warnIfLeftOpen() {
  warning = true;
  try {
    const files = existsSync(sitesDir()) ? readdirSync(sitesDir()) : [];
    for (const file of files.filter((f) => f.startsWith(OPEN))) {
      const { response } = await dialog.showMessageBox({
        type: "warning",
        title: "terminus",
        message: "The telescope may still be open",
        detail:
          `terminus stopped before it could confirm that the telescope at ${file.slice(OPEN.length)} ` +
          "was parked, or is still parking it. The Sun can destroy an open telescope's camera. " +
          `${WHAT_TO_DO}\n\nLog: ${logPath()}`,
        buttons: ["It is closed", "Remind me next time"],
        defaultId: 1,
        cancelId: 1,
      });
      if (response === 0) rmSync(path.join(sitesDir(), file), { force: true });
    }
  } catch (e) {
    dialog.showErrorBox(
      "The telescope may still be open",
      `terminus could not check or clear its record of it: ${(e as Error).message}\n\n` +
        `If you used a telescope: ${WHAT_TO_DO}`,
    );
  } finally {
    warning = false;
  }
}

function fromOurPage(e: IpcMainInvokeEvent) {
  if (e.senderFrame?.url !== indexUrl) throw new Error("IPC from an unexpected frame");
}

function writeDevSession(sc: Sidecar) {
  const active = path.join(app.getPath("userData"), "DevToolsActivePort");
  const cdpPort = readFileSync(active, "utf8").split("\n")[0];
  const dir = path.join(app.getPath("userData"), "dev");
  mkdirSync(dir, { recursive: true });
  const file = path.join(dir, "session.json");
  const info = { cdp: `http://127.0.0.1:${cdpPort}`, sidecar: sc.url, token: sc.token };
  writeFileSync(file, JSON.stringify(info, null, 2) + "\n", { mode: 0o600 });
  console.log(`terminus dev session: ${file}`);
}

const PHOTO_EXTENSIONS = ["jpg", "jpeg", "png", "tif", "tiff"];
// A photo's file name as the sidecar lists it; the sidecar refuses any it does not.
const isName = (n: unknown): n is string =>
  typeof n === "string" && n.length > 0 && n.length < 256 && !/[\\/]/.test(n);

// A park walks the tube clear of the Sun and then stows: minutes, not seconds.
// The quit waits as long, since the sidecar parks on its way out.
const SCOPE_MOTION_MS = 5 * 60_000;

const TAGS: unknown[] = ["false edge", "pocket", "near object"];
// telescope.FRAME_NAME: az020_alt29.50_sky000.jpg
const COLUMN_FRAME = /^az\d{3}_alt[\d.]+_sky\d{3}\.(jpe?g|png)$/;

// The sidecar's own rule (server.HOST): a bare name or address, no scheme, port or path.
const HOST = /^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$/;

// Every renderer call is checked here: the sender must be our page, and each
// argument must have the shape the sidecar expects before it is forwarded.
function registerIpc(sc: Sidecar, win: () => BrowserWindow | undefined) {
  const handle = (channel: string, fn: (...args: unknown[]) => unknown) =>
    ipcMain.handle(channel, (e, ...args) => (fromOurPage(e), fn(...args)));
  const shortString = (v: unknown, what: string) => {
    if (typeof v !== "string" || v.length === 0 || v.length > 64)
      throw new Error(`${what} must be a short string`);
    return v;
  };
  // Copying hundreds of full-size photos takes longer than an ordinary call.
  const create = (photos: string[]) => request<AppState>(sc, "/sites", { photos }, 10 * 60_000);

  handle("state:get", () => request<AppState>(sc, "/state"));
  handle("state:tab", (tab) =>
    request<AppState>(sc, "/state/tab", { tab: shortString(tab, "tab") }),
  );
  handle("sites:list", () => request(sc, "/sites"));
  handle("site:open", (slug) =>
    request<AppState>(sc, "/site/open", { slug: shortString(slug, "site") }),
  );
  handle("site:rename", (slug, name) => {
    if (typeof name !== "string" || name.length > 200) throw new Error("expected a site name");
    return request<AppState>(sc, "/site/rename", { slug: shortString(slug, "site"), name });
  });
  handle("site:delete", (slug) =>
    request<AppState>(sc, "/site/delete", { slug: shortString(slug, "site") }),
  );
  handle("site:spin", (deg) => {
    if (typeof deg !== "number" || !Number.isFinite(deg)) throw new Error("spin must be a number");
    return request<AppState>(sc, "/site/spin", { deg });
  });
  handle("site:horizon", () => view(sc, "/site/horizon"));
  handle("site:disc", () => view(sc, "/site/disc"));
  handle("site:image", (name) => {
    if (name === "disagree" || name === "outline" || name === "progress")
      return view(sc, `/site/${name}.png`);
    if (name !== "panorama" && name !== "disc") throw new Error("unknown image");
    return view(sc, `/site/${name}.jpg`);
  });
  handle("site:frames", () => view(sc, "/site/frames"));
  handle("site:frame-image", (kind, name) => {
    if (kind !== "footprint" && kind !== "thumb") throw new Error("unknown frame image");
    if (!isName(name)) throw new Error("expected a photo name");
    const file = kind === "footprint" ? "footprint.png" : "thumb.jpg";
    return view(sc, `/site/frame/${file}?name=${encodeURIComponent(name)}`);
  });
  handle("site:build-image", (kind, layer) => {
    if (kind !== "layer" && kind !== "verdict") throw new Error("unknown build image");
    if (typeof layer !== "string" || !/^layer\d{4}\.tif$/.test(layer))
      throw new Error("expected a layer file name");
    const file = kind === "layer" ? "layer.webp" : "verdict.png";
    return view(sc, `/site/frame/${file}?layer=${layer}`);
  });
  handle("site:curate", (off, restitch) => {
    if (!Array.isArray(off) || off.length > 500 || !off.every(isName))
      throw new Error("expected a list of photo names");
    if (typeof restitch !== "boolean") throw new Error("restitch must be a boolean");
    return request<AppState>(sc, "/site/frames", { off, restitch });
  });
  handle("scope:discover", () => request(sc, "/scope/discover"));
  handle("scope:status", () => request(sc, "/scope/status", undefined, 120_000));
  handle("scope:connect", (host) => {
    if (typeof host !== "string" || !HOST.test(host)) throw new Error("expected a host name or IP");
    return request<AppState>(sc, "/scope/connect", { host }, 120_000);
  });
  handle("scope:park", () => request(sc, "/scope/park", {}, SCOPE_MOTION_MS));
  handle("scope:disconnect", () => request<AppState>(sc, "/scope/disconnect", {}, SCOPE_MOTION_MS));
  handle("scope:point", (az, alt) => {
    const num = (v: unknown) => typeof v === "number" && Number.isFinite(v);
    if (!num(az) || !num(alt)) throw new Error("az and alt must be numbers");
    return request(sc, "/scope/point", { az, alt }, SCOPE_MOTION_MS);
  });
  // Asked here, in a native dialog, so that neither the page nor a script driving it
  // can answer for the person at the telescope.
  handle("scope:sun-mode", async (mode) => {
    if (mode !== "sun" && mode !== "shade") throw new Error("expected sun or shade");
    if (mode === "shade") {
      const opts = {
        type: "warning" as const,
        message: "Is the telescope in shade, or covered?",
        detail:
          "Look at it before you answer. In shade, terminus may point anywhere outside 30° of " +
          "the Sun. If sunlight then reaches the telescope, switch back at once.",
        buttons: ["Cancel", "It is in shade"],
        defaultId: 0,
        cancelId: 0,
      };
      const w = win();
      const { response } = await (w ? dialog.showMessageBox(w, opts) : dialog.showMessageBox(opts));
      if (response !== 1) return request<AppState>(sc, "/state");
    }
    return setSunMode(sc, mode);
  });
  handle("scope:frame", (ms) => {
    if (typeof ms !== "number" || !Number.isFinite(ms))
      throw new Error("exposure must be a number");
    return request(sc, "/scope/frame", { exposure_ms: ms }, 120_000);
  });
  handle("scope:frame-preview", () => view(sc, "/scope/frame.jpg"));
  handle("site:columns", () => view(sc, "/site/columns"));
  handle("site:column-edit", (az, change) => {
    if (typeof az !== "number" || !Number.isFinite(az)) throw new Error("az must be a number");
    const c = (change ?? {}) as { included?: unknown; tags?: unknown };
    const body: { az: number; included?: boolean; tags?: string[] } = { az };
    if (c.included !== undefined) {
      if (typeof c.included !== "boolean") throw new Error("included must be true or false");
      body.included = c.included;
    }
    if (c.tags !== undefined) {
      if (!Array.isArray(c.tags) || !c.tags.every((t) => TAGS.includes(t)))
        throw new Error("unknown tag");
      body.tags = c.tags;
    }
    return request(sc, "/site/columns/edit", body, 120_000);
  });
  // The full fit searches every yaw and tilt: minutes on a slow machine.
  handle("site:columns-fit", () => request(sc, "/site/columns/fit", {}, 15 * 60_000));
  handle("site:columns-apply", () => request<AppState>(sc, "/site/columns/apply", {}));
  handle("site:column-frame", (az, name) => {
    if (typeof az !== "number" || !Number.isFinite(az)) throw new Error("az must be a number");
    if (typeof name !== "string" || !COLUMN_FRAME.test(name))
      throw new Error("expected a frame name");
    return view(sc, `/site/column/frame.jpg?az=${az}&name=${encodeURIComponent(name)}`);
  });
  handle("site:column-click", (az, name, p1, p2, sky) => {
    if (typeof az !== "number" || !Number.isFinite(az)) throw new Error("az must be a number");
    if (typeof name !== "string" || !COLUMN_FRAME.test(name))
      throw new Error("expected a frame name");
    const pt = (v: unknown) =>
      Array.isArray(v) &&
      v.length === 2 &&
      v.every((x) => typeof x === "number" && x >= 0 && x <= 1);
    if (!pt(p1) || !pt(p2) || !pt(sky)) throw new Error("points are [x, y] in 0-1 fractions");
    return request(sc, "/site/columns/click", { az, name, p1, p2, sky }, 120_000);
  });
  // The file dialog is opened here, not in the page, so the page never chooses paths.
  handle("site:pick", async () => {
    const w = win();
    const opts = {
      title: "Choose the photographs of this site",
      properties: ["openFile", "multiSelections"] as ("openFile" | "multiSelections")[],
      filters: [{ name: "Photos", extensions: PHOTO_EXTENSIONS }],
    };
    const res = w ? await dialog.showOpenDialog(w, opts) : await dialog.showOpenDialog(opts);
    return res.canceled || res.filePaths.length === 0 ? null : create(res.filePaths);
  });
  // Dropped files: the preload turns each File into its path. The sidecar checks
  // that every one is an existing photo before copying anything.
  handle("site:create", (paths) => {
    if (
      !Array.isArray(paths) ||
      paths.length === 0 ||
      paths.length > 500 ||
      !paths.every(
        (p) =>
          typeof p === "string" &&
          p.length < 4096 &&
          path.isAbsolute(p) &&
          PHOTO_EXTENSIONS.includes(path.extname(p).slice(1).toLowerCase()),
      )
    )
      throw new Error("expected a list of absolute photo paths");
    return create(paths as string[]);
  });
}

// A packaged app carries its own Hugin; in dev, a vendored copy if there is one,
// else PATH.
function huginDir(): string | undefined {
  if (app.isPackaged) return path.join(process.resourcesPath, "hugin", "bin");
  const vendored = path.resolve(__dirname, "..", "vendor", "hugin", "bin");
  return existsSync(vendored) ? vendored : undefined;
}

function createWindow() {
  const win = new BrowserWindow({
    width: 1100,
    height: 750,
    title: "terminus",
    webPreferences: {
      preload: path.join(__dirname, "preload.js"),
      contextIsolation: true,
      sandbox: true,
      nodeIntegration: false,
      webSecurity: true,
    },
  });
  win.loadFile(indexHtml);
  return win;
}

// How to start the engine: the frozen one a packaged app carries (packaging/engine.spec),
// or the repo's .venv in dev.
function engine(): { command: string; args: string[]; cwd: string } {
  if (app.isPackaged) {
    const dir = path.join(process.resourcesPath, "engine");
    const exe = process.platform === "win32" ? "terminus-engine.exe" : "terminus-engine";
    return { command: path.join(dir, exe), args: [], cwd: dir };
  }
  const repo = path.resolve(__dirname, "..", "..");
  const venvPython = process.platform === "win32" ? ".venv/Scripts/python.exe" : ".venv/bin/python";
  const python = process.env.TERMINUS_PYTHON ?? path.join(repo, venvPython);
  return { command: python, args: ["-m", "terminus.server"], cwd: repo };
}

async function boot() {
  mkdirSync(path.dirname(logPath()), { recursive: true });
  await warnIfLeftOpen(); // before the engine: it may not start, and a new link writes a new file
  if (quitting) return app.quit(); // asked for while the warning was up
  const hugin = huginDir();
  const { command, args, cwd } = engine();
  const sc = (sidecar = await startSidecar({
    command,
    args: [
      ...args,
      "--sites",
      sitesDir(),
      ...(hugin ? ["--hugin", hugin] : []),
      ...(dev ? ["--dev"] : []),
    ],
    cwd,
    logPath: logPath(),
    expectedVersion: app.getVersion(),
  }));
  sc.proc.on("exit", (code, signal) => {
    if (quitting) return;
    dialog.showErrorBox(
      "terminus engine stopped",
      `It exited (${signal ?? `code ${code}`}).\n\nLog: ${logPath()}`,
    );
    warnIfLeftOpen().finally(() => app.quit());
  });
  if (dev) writeDevSession(sc);

  // Handlers before the window, so the page's first call finds them.
  const holder: { win?: BrowserWindow } = {};
  registerIpc(sc, () => holder.win);
  holder.win = createWindow();
}

app.on("web-contents-created", (_e, wc) => {
  wc.on("will-navigate", (e) => e.preventDefault());
  wc.on("will-attach-webview", (e) => e.preventDefault());
  wc.setWindowOpenHandler(() => ({ action: "deny" }));
});

if (!app.requestSingleInstanceLock()) {
  app.quit();
} else {
  app.on("second-instance", () => {
    const win = BrowserWindow.getAllWindows()[0];
    if (win?.isMinimized()) win.restore();
    win?.focus();
  });
  app
    .whenReady()
    .then(() => {
      session.defaultSession.setPermissionRequestHandler((_wc, _perm, cb) => cb(false));
      return boot();
    })
    .catch((e: Error) => {
      dialog.showErrorBox("terminus could not start", `${e.message}\n\nLog: ${logPath()}`);
      app.quit();
    });
}

app.on("window-all-closed", () => app.quit());
app.on("before-quit", () => (quitting = true));
// Hold the quit until the sidecar has exited and any warning is answered.
app.on("will-quit", (e) => {
  if (warning) return e.preventDefault();
  const proc = sidecar?.proc;
  if (!proc || proc.exitCode !== null || proc.signalCode !== null) return;
  e.preventDefault();
  if (stopping) return;
  stopping = true;
  stopSidecar(proc, SCOPE_MOTION_MS)
    .finally(() => {
      sidecar = undefined;
      return warnIfLeftOpen();
    })
    .finally(() => app.quit());
});
