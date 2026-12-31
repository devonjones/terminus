// main.ts wiring: IPC checks, crash and quit handling. Electron and the sidecar are mocked.
import { EventEmitter } from "node:events";
import os from "node:os";
import path from "node:path";
import { pathToFileURL } from "node:url";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const h = vi.hoisted(() => {
  // eslint-disable-next-line @typescript-eslint/no-require-imports
  const { EventEmitter } = require("node:events") as typeof import("node:events");
  const app = Object.assign(new EventEmitter(), {
    isPackaged: false,
    commandLine: { appendSwitch: vi.fn(), hasSwitch: vi.fn(() => false) },
    getPath: vi.fn(),
    getVersion: () => "0.1.0",
    requestSingleInstanceLock: () => true,
    whenReady: vi.fn(),
    quit: vi.fn(),
    exit: vi.fn(),
  });
  return {
    app,
    handlers: new Map<string, (...a: unknown[]) => unknown>(),
    windowEvents: new Map<string, (...a: unknown[]) => unknown>(),
    showErrorBox: vi.fn(),
    startSidecar: vi.fn(),
    stopSidecar: vi.fn(async () => {}),
    request: vi.fn(async (_sc: unknown, p: string, body?: unknown) => ({ p, body })),
    view: vi.fn(async (_sc: unknown, p: string) => ({ view: p })),
    showOpenDialog: vi.fn(),
    showMessageBox: vi.fn(async () => ({ response: 1 })),
    // No vendored Hugin, whatever this checkout holds.
    existsSync: vi.fn((file: string) => file.endsWith("sites")),
    readdirSync: vi.fn((): string[] => []), // no telescope left open
    rmSync: vi.fn(),
  };
});

vi.mock("node:fs", async (original) => ({
  ...(await original<typeof import("node:fs")>()),
  existsSync: h.existsSync,
  readdirSync: h.readdirSync,
  rmSync: h.rmSync,
}));
vi.mock("electron", () => ({
  app: h.app,
  BrowserWindow: class {
    static getAllWindows = () => [];
    loadFile = vi.fn();
    setTitle = vi.fn();
    on = (event: string, fn: (...a: unknown[]) => unknown) => h.windowEvents.set(event, fn);
  },
  dialog: {
    showErrorBox: h.showErrorBox,
    showOpenDialog: h.showOpenDialog,
    showMessageBox: h.showMessageBox,
  },
  ipcMain: { handle: (ch: string, fn: (...a: unknown[]) => unknown) => h.handlers.set(ch, fn) },
  session: { defaultSession: { setPermissionRequestHandler: vi.fn() } },
}));
vi.mock("./sidecar", () => ({
  startSidecar: h.startSidecar,
  stopSidecar: h.stopSidecar,
  request: h.request,
  view: h.view,
}));

let proc: EventEmitter & { exitCode: number | null; signalCode: string | null };

async function boot(start: () => Promise<unknown> = async () => ({ url: "u", token: "t", proc })) {
  vi.resetModules();
  h.handlers.clear();
  h.app.removeAllListeners();
  h.startSidecar.mockImplementation(start);
  let ready!: () => void;
  h.app.whenReady.mockReturnValue(new Promise<void>((r) => (ready = r)));
  await import("./main");
  ready();
  await vi.waitFor(() =>
    expect(h.handlers.size + h.showErrorBox.mock.calls.length).toBeGreaterThan(0),
  );
}

// main.ts lives in dist/ at runtime; under vitest __dirname is main/.
const ourPage = { senderFrame: { url: pathToFileURL(path.join(__dirname, "index.html")).href } };

beforeEach(() => {
  vi.clearAllMocks();
  h.app.getPath.mockReturnValue(path.join(os.tmpdir(), "terminus-main-test"));
  proc = Object.assign(new EventEmitter(), { exitCode: null, signalCode: null });
});

describe("IPC", () => {
  it("forwards calls from our page to the sidecar", async () => {
    await boot();
    expect(await h.handlers.get("state:get")!(ourPage)).toEqual({ p: "/state", body: undefined });
    expect(await h.handlers.get("state:tab")!(ourPage, "fit")).toEqual({
      p: "/state/tab",
      body: { tab: "fit" },
    });
  });

  it("refuses calls from any other frame", async () => {
    await boot();
    const evil = { senderFrame: { url: "https://evil.example/" } };
    expect(() => h.handlers.get("state:get")!(evil)).toThrow("unexpected frame");
    expect(() => h.handlers.get("state:tab")!(evil, "fit")).toThrow("unexpected frame");
    expect(() => h.handlers.get("state:get")!({ senderFrame: null })).toThrow("unexpected frame");
    expect(h.request).not.toHaveBeenCalled();
  });

  it.each([3, null, { tab: "fit" }, "x".repeat(65), ""])("refuses tab %j", async (tab) => {
    await boot();
    expect(() => h.handlers.get("state:tab")!(ourPage, tab)).toThrow("short string");
    expect(h.request).not.toHaveBeenCalled();
  });
});

describe("dev mode gating", () => {
  const argv = process.argv;
  afterEach(() => {
    process.argv = argv;
    h.app.isPackaged = false;
    h.app.commandLine.hasSwitch.mockReturnValue(false);
  });

  it("opens the DevTools port only with --dev in an unpackaged build", async () => {
    process.argv = [...argv, "--dev"];
    await boot();
    expect(h.app.commandLine.appendSwitch).toHaveBeenCalledWith("remote-debugging-port", "0");
  });

  it("ignores --dev in a packaged build", async () => {
    process.argv = [...argv, "--dev"];
    h.app.isPackaged = true;
    await boot();
    expect(h.app.commandLine.appendSwitch).not.toHaveBeenCalled();
    expect(h.app.exit).not.toHaveBeenCalled();
  });

  it("refuses to run a packaged build launched with a DevTools port", async () => {
    h.app.isPackaged = true;
    h.app.commandLine.hasSwitch.mockReturnValue(true);
    await boot();
    expect(h.app.exit).toHaveBeenCalledWith(1);
  });
});

describe("site IPC", () => {
  const call = (ch: string, ...args: unknown[]) => h.handlers.get(ch)!(ourPage, ...args);

  it("forwards the site calls to their sidecar routes", async () => {
    await boot();
    expect(await call("sites:list")).toEqual({ p: "/sites", body: undefined });
    expect(await call("site:open", "site-a")).toEqual({
      p: "/site/open",
      body: { slug: "site-a" },
    });
    expect(await call("site:spin", 120)).toEqual({ p: "/site/spin", body: { deg: 120 } });
    expect(await call("site:horizon")).toEqual({ view: "/site/horizon" });
    expect(await call("site:disc")).toEqual({ view: "/site/disc" });
    expect(await call("site:image", "disc")).toEqual({ view: "/site/disc.jpg" });
    expect(await call("site:create", ["/p/a.jpg"])).toEqual({
      p: "/sites",
      body: { photos: ["/p/a.jpg"] },
    });
    expect(await call("site:image", "disagree")).toEqual({ view: "/site/disagree.png" });
    expect(await call("site:build-image", "layer", "layer0003.tif")).toEqual({
      view: "/site/frame/layer.webp?layer=layer0003.tif",
    });
    expect(await call("site:build-image", "verdict", "layer0003.tif")).toEqual({
      view: "/site/frame/verdict.png?layer=layer0003.tif",
    });
    expect(await call("site:image", "outline")).toEqual({ view: "/site/outline.png" });
    expect(await call("site:image", "progress")).toEqual({ view: "/site/progress.png" });
    expect(await call("site:rename", "site-a", "Back yard")).toEqual({
      p: "/site/rename",
      body: { slug: "site-a", name: "Back yard" },
    });
    expect(await call("site:delete", "site-a")).toEqual({
      p: "/site/delete",
      body: { slug: "site-a" },
    });
    expect(await call("site:frames")).toEqual({ view: "/site/frames" });
    expect(await call("site:frame-image", "thumb", "a b&c.jpg")).toEqual({
      view: "/site/frame/thumb.jpg?name=a%20b%26c.jpg",
    });
    expect(await call("site:frame-image", "footprint", "a.jpg")).toEqual({
      view: "/site/frame/footprint.png?name=a.jpg",
    });
    expect(await call("site:curate", ["a.jpg"], true)).toEqual({
      p: "/site/frames",
      body: { off: ["a.jpg"], restitch: true },
    });
  });

  it.each([
    ["site:open", [3]],
    ["site:open", ["x".repeat(65)]],
    ["site:spin", ["90"]],
    ["site:spin", [Number.NaN]],
    ["site:image", ["../secrets"]],
    ["site:create", ["/p/a.jpg"]],
    ["site:create", [[]]],
    ["site:create", [[3]]],
    ["site:create", [Array(501).fill("/p/a.jpg")]],
    ["site:create", [["p/a.jpg"]]],
    ["site:create", [["/p/notes.txt"]]],
    ["site:frame-image", ["layer", "a.jpg"]],
    ["site:frame-image", ["thumb", "../a.jpg"]],
    ["site:frame-image", ["thumb", "a\\b.jpg"]],
    ["site:frame-image", ["thumb", ""]],
    ["site:curate", ["a.jpg", false]],
    ["site:curate", [["a.jpg"], "yes"]],
    ["site:curate", [["x/a.jpg"], false]],
    ["site:curate", [Array(501).fill("a.jpg"), false]],
    ["site:build-image", ["photo", "layer0003.tif"]],
    ["site:build-image", ["layer", "../layer0003.tif"]],
    ["site:build-image", ["layer", "layer0003.png"]],
    ["site:build-image", ["verdict", "label0003.tif"]],
    ["site:rename", ["site-a", 3]],
    ["site:rename", ["site-a", "x".repeat(201)]],
    ["scope:connect", [3]],
    ["scope:connect", [""]],
    ["scope:connect", ["http://10.5.2.65"]],
    ["scope:connect", ["10.5.2.65:32323"]],
    ["scope:connect", ["10.5.2.65/api"]],
    ["scope:point", ["260", 30]],
    ["scope:point", [260, Number.NaN]],
    ["scope:frame", ["2"]],
    ["scope:frame", [Number.POSITIVE_INFINITY]],
    ["site:column-edit", ["40", {}]],
    ["site:column-edit", [40, { included: "no" }]],
    ["site:column-edit", [40, { tags: ["cloud"] }]],
    ["site:column-frame", [40, "../photo_mask.yaml"]],
    ["site:column-frame", ["40", "az040_alt23.00_sky045.jpg"]],
    ["site:column-click", [40, "az040_alt23.00_sky045.jpg", [0, 0.5], [1, 0.5], [0.5, 2]]],
    ["site:column-click", [40, "../x.jpg", [0, 0.5], [1, 0.5], [0.5, 0.1]]],
    ["site:column-click", [40, "az040_alt23.00_sky045.jpg", [0, 0.5], [1], [0.5, 0.1]]],
  ])("%s refuses %j before it reaches the sidecar", async (ch, args) => {
    await boot();
    expect(() => call(ch, ...args)).toThrow();
    expect(h.request).not.toHaveBeenCalled();
    expect(h.view).not.toHaveBeenCalled();
  });

  it("every site channel checks the sender frame", async () => {
    await boot();
    const evil = { senderFrame: { url: "https://evil.example/" } };
    for (const ch of [
      "sites:list",
      "site:open",
      "site:spin",
      "site:horizon",
      "site:disc",
      "site:image",
      "site:pick",
      "site:create",
      "site:frames",
      "site:frame-image",
      "site:curate",
      "site:rename",
      "site:delete",
      "site:build-image",
      "scope:discover",
      "scope:status",
      "scope:connect",
      "scope:park",
      "scope:disconnect",
      "scope:point",
      "scope:frame",
      "scope:frame-preview",
      "site:columns",
      "site:column-edit",
      "site:columns-fit",
      "site:column-frame",
      "site:column-click",
      "site:columns-apply",
    ])
      expect(() => h.handlers.get(ch)!(evil, "x"), ch).toThrow("unexpected frame");
  });

  it("the scope channels reach their routes; motion gets minutes, not 10 s", async () => {
    await boot();
    expect(await call("scope:connect", "10.5.2.65")).toEqual({
      p: "/scope/connect",
      body: { host: "10.5.2.65" },
    });
    expect(await call("scope:status")).toEqual({ p: "/scope/status" });
    expect(await call("scope:discover")).toEqual({ p: "/scope/discover" });
    expect(await call("scope:frame", 2)).toEqual({ p: "/scope/frame", body: { exposure_ms: 2 } });
    expect(await call("scope:frame-preview")).toEqual({ view: "/scope/frame.jpg" });
    h.request.mockClear();
    expect(await call("scope:park")).toEqual({ p: "/scope/park", body: {} });
    expect(await call("scope:disconnect")).toEqual({ p: "/scope/disconnect", body: {} });
    expect(await call("scope:point", 260, 30)).toEqual({
      p: "/scope/point",
      body: { az: 260, alt: 30 },
    });
    for (const c of h.request.mock.calls) expect((c as unknown[])[3]).toBe(5 * 60_000);
  });

  it("the column channels reach their routes", async () => {
    await boot();
    expect(await call("site:columns")).toEqual({ view: "/site/columns" });
    expect(await call("site:columns-apply")).toEqual({ p: "/site/columns/apply", body: {} });
    expect(await call("site:column-edit", 40, { included: false, tags: ["pocket"] })).toEqual({
      p: "/site/columns/edit",
      body: { az: 40, included: false, tags: ["pocket"] },
    });
    expect(await call("site:column-frame", 40, "az040_alt23.00_sky045.jpg")).toEqual({
      view: "/site/column/frame.jpg?az=40&name=az040_alt23.00_sky045.jpg",
    });
    h.request.mockClear();
    expect(await call("site:columns-fit")).toEqual({ p: "/site/columns/fit", body: {} });
    expect((h.request.mock.calls[0] as unknown[])[3]).toBe(15 * 60_000);
  });

  it("copying a drop gets a long timeout, not the ordinary 10 s", async () => {
    await boot();
    await call("site:create", ["/p/a.jpg"]);
    expect((h.request.mock.calls[0] as unknown[])[3]).toBe(10 * 60_000);
  });

  it("the file dialog picks the photos; cancelling creates nothing", async () => {
    await boot();
    h.showOpenDialog.mockResolvedValueOnce({ canceled: true, filePaths: [] });
    expect(await call("site:pick")).toBeNull();
    expect(h.request).not.toHaveBeenCalled();
    h.showOpenDialog.mockResolvedValueOnce({
      canceled: false,
      filePaths: ["/p/a.jpg", "/p/b.jpg"],
    });
    expect(await call("site:pick")).toEqual({
      p: "/sites",
      body: { photos: ["/p/a.jpg", "/p/b.jpg"] },
    });
  });
});

describe("sidecar arguments", () => {
  it("keeps sites under userData and, in dev with no vendored Hugin, passes none", async () => {
    await boot();
    const args: string[] = h.startSidecar.mock.calls[0][0].args;
    const at = args.indexOf("--sites");
    expect(args[at + 1]).toBe(path.join(os.tmpdir(), "terminus-main-test", "sites"));
    expect(args[args.indexOf("--log") + 1]).toBe(
      path.join(os.tmpdir(), "terminus-main-test", "sidecar.log"),
    );
    expect(args).not.toContain("--hugin");
  });

  it.each([
    ["win32", "terminus-engine.exe"],
    ["linux", "terminus-engine"],
  ])("a packaged build on %s runs its own %s and Hugin", async (platform, exe) => {
    const real = process.platform;
    Object.defineProperty(process, "platform", { value: platform });
    h.app.isPackaged = true;
    const resources = (process as unknown as { resourcesPath?: string }).resourcesPath;
    (process as unknown as { resourcesPath: string }).resourcesPath = "/opt/terminus/resources";
    try {
      await boot();
      const { command, args } = h.startSidecar.mock.calls[0][0];
      expect(command).toBe(path.join("/opt/terminus/resources", "engine", exe));
      expect(args[0]).toBe("--sites"); // no `-m terminus.server`: the engine is the program
      expect(args[args.indexOf("--hugin") + 1]).toBe(
        path.join("/opt/terminus/resources", "hugin", "bin"),
      );
    } finally {
      Object.defineProperty(process, "platform", { value: real });
      h.app.isPackaged = false;
      (process as unknown as { resourcesPath?: string }).resourcesPath = resources;
    }
  });
});

describe("lifecycle", () => {
  it("shows a plain error and quits when the engine will not start", async () => {
    await boot(async () => Promise.reject(new Error("could not run python: ENOENT")));
    await vi.waitFor(() => expect(h.app.quit).toHaveBeenCalled());
    expect(h.showErrorBox.mock.calls[0][1]).toContain("could not run python: ENOENT");
    expect(h.handlers.size).toBe(0);
  });

  it("reports an engine that dies while running, then quits", async () => {
    await boot();
    proc.emit("exit", null, "SIGKILL");
    expect(h.showErrorBox).toHaveBeenCalledWith(
      "terminus engine stopped",
      expect.stringContaining("SIGKILL"),
    );
    await vi.waitFor(() => expect(h.app.quit).toHaveBeenCalled());
    expect(h.showMessageBox).not.toHaveBeenCalled(); // no telescope was left open
  });

  it("does not report the engine's exit during a quit", async () => {
    await boot();
    h.app.emit("before-quit");
    proc.emit("exit", 0, null);
    expect(h.showErrorBox).not.toHaveBeenCalled();
  });

  it("holds the quit until the sidecar is stopped", async () => {
    await boot();
    const e = { preventDefault: vi.fn() };
    h.app.emit("will-quit", e);
    expect(e.preventDefault).toHaveBeenCalled();
    // Long enough for the park the sidecar runs on its way out, not the 5 s default.
    expect(h.stopSidecar).toHaveBeenCalledWith(proc, 5 * 60_000);
    await vi.waitFor(() => expect(h.app.quit).toHaveBeenCalled());
  });

  describe("a telescope left open", () => {
    const note = path.join(os.tmpdir(), "terminus-main-test", "sites", "telescope-open-10.5.2.65");
    const leaveOpen = () =>
      h.readdirSync.mockReturnValue(["a-site", "telescope.lock", path.basename(note)]);
    afterEach(() => h.readdirSync.mockReturnValue([]));
    const pending = () => {
      let answer!: (response: number) => void;
      h.showMessageBox.mockReturnValueOnce(
        new Promise((r) => (answer = (response) => r({ response }))),
      );
      return (response: number) => answer(response);
    };
    const asked = () => vi.waitFor(() => expect(h.showMessageBox).toHaveBeenCalledOnce());
    const quit = () => vi.waitFor(() => expect(h.app.quit).toHaveBeenCalled());

    it("is told on closing, and a second close does not dismiss it", async () => {
      await boot();
      leaveOpen();
      const answer = pending();
      let parked!: () => void;
      h.stopSidecar.mockReturnValueOnce(new Promise<void>((r) => (parked = r)));
      h.app.emit("will-quit", { preventDefault: vi.fn() });
      await new Promise((r) => setTimeout(r));
      expect(h.showMessageBox).not.toHaveBeenCalled(); // the park may yet succeed
      const during = { preventDefault: vi.fn() };
      h.app.emit("will-quit", during);
      expect(during.preventDefault).toHaveBeenCalled();
      expect(h.stopSidecar).toHaveBeenCalledOnce();
      parked();
      await asked();
      expect(h.showMessageBox).toHaveBeenCalledWith(
        expect.objectContaining({
          detail: expect.stringContaining("10.5.2.65"),
          buttons: ["It is closed", "Remind me next time"],
          defaultId: 1,
          cancelId: 1,
        }),
      );
      const again = { preventDefault: vi.fn() };
      h.app.emit("will-quit", again);
      expect(again.preventDefault).toHaveBeenCalled();
      expect(h.app.quit).not.toHaveBeenCalled();
      answer(1); // remind me: the note stays
      await quit();
      expect(h.rmSync).not.toHaveBeenCalled();
    });

    it("is told at the next start, before a telescope can be linked", async () => {
      leaveOpen();
      const answer = pending();
      const booted = boot();
      await asked();
      expect(h.startSidecar).not.toHaveBeenCalled();
      answer(0);
      await booted;
      expect(h.rmSync).toHaveBeenCalledWith(note, { force: true });
      expect(h.app.quit).not.toHaveBeenCalled();
    });

    it("is told of each telescope", async () => {
      h.readdirSync.mockReturnValue(["telescope-open-a", "telescope-open-b"]);
      h.showMessageBox.mockResolvedValueOnce({ response: 1 });
      h.showMessageBox.mockResolvedValueOnce({ response: 0 });
      await boot();
      const told = (h.showMessageBox.mock.calls as unknown as [{ detail: string }][]).map(
        ([box]) => box.detail,
      );
      expect(told).toEqual([
        expect.stringContaining("the telescope at a was"),
        expect.stringContaining("the telescope at b was"),
      ]);
      const b = path.join(path.dirname(note), "telescope-open-b");
      expect(h.rmSync.mock.calls).toEqual([[b, { force: true }]]);
    });

    it("quits after the answer if asked to while the start-up warning was up", async () => {
      leaveOpen();
      const answer = pending();
      void boot();
      await asked();
      const e = { preventDefault: vi.fn() };
      h.app.emit("before-quit");
      h.app.emit("will-quit", e);
      expect(e.preventDefault).toHaveBeenCalled();
      expect(h.app.quit).not.toHaveBeenCalled();
      answer(1);
      await quit();
      expect(h.startSidecar).not.toHaveBeenCalled();
    });

    it("is told even when the engine will not start", async () => {
      leaveOpen();
      await boot(async () => Promise.reject(new Error("ENOENT")));
      expect(h.showMessageBox).toHaveBeenCalledOnce();
    });

    it("is told when the engine dies, before the app goes", async () => {
      await boot();
      leaveOpen();
      const answer = pending();
      proc.emit("exit", null, "SIGKILL");
      await asked();
      expect(h.app.quit).not.toHaveBeenCalled();
      answer(1);
      await quit();
    });

    it("is told in a plain box if the note cannot be read, and the app still goes", async () => {
      await boot();
      h.readdirSync.mockImplementationOnce(() => {
        throw new Error("EACCES");
      });
      h.app.emit("will-quit", { preventDefault: vi.fn() });
      await quit();
      expect(h.showErrorBox).toHaveBeenCalledWith(
        "The telescope may still be open",
        expect.stringContaining("EACCES"),
      );
      const after = { preventDefault: vi.fn() };
      h.app.emit("will-quit", after);
      expect(after.preventDefault).not.toHaveBeenCalled();
    });
  });

  it.each(["close", "query-session-end"])("holds a window's %s until the park", async (event) => {
    await boot();
    let parked!: () => void;
    h.stopSidecar.mockReturnValueOnce(new Promise<void>((r) => (parked = r)));
    const e = { preventDefault: vi.fn() };
    h.windowEvents.get(event)!(e);
    h.windowEvents.get("query-session-end")!(e); // Windows may ask again
    expect(e.preventDefault).toHaveBeenCalledTimes(2);
    expect(h.stopSidecar).toHaveBeenCalledOnce();
    expect(h.app.quit).not.toHaveBeenCalled();
    expect(() => h.handlers.get("scope:point")!(ourPage, 90, 40)).toThrow("closing");
    expect(h.request).not.toHaveBeenCalled();

    proc.emit("exit", 0, null);
    expect(h.showErrorBox).not.toHaveBeenCalled(); // the exit was asked for
    parked();
    await vi.waitFor(() => expect(h.app.quit).toHaveBeenCalled());
    // Even if the engine had to be killed and has not reported its exit yet.
    const after = { preventDefault: vi.fn() };
    h.windowEvents.get("close")!(after);
    h.app.emit("will-quit", after);
    expect(after.preventDefault).not.toHaveBeenCalled();
  });

  it("lets the quit through once the sidecar has exited", async () => {
    await boot();
    proc.exitCode = 0;
    const e = { preventDefault: vi.fn() };
    h.app.emit("will-quit", e);
    expect(e.preventDefault).not.toHaveBeenCalled();
    expect(h.stopSidecar).not.toHaveBeenCalled();
  });
});
