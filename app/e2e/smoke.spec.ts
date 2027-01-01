// Launch the real app (Electron + Python sidecar from the repo's .venv) and drive it.
import { _electron as electron, expect, test } from "@playwright/test";
import { execFile } from "node:child_process";
import { cpSync, existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import { promisify } from "node:util";

const appDir = path.resolve(__dirname, "..");

test("shows the sidecar's state, changes tab, and parks the sidecar on quit", async () => {
  const app = await electron.launch({ args: [appDir] });
  const win = await app.firstWindow();
  await expect(win.locator("footer")).toHaveText(
    "engine 0.4.0 · site: none · scope: none · sun mode: SUN",
  );
  await win.getByRole("tab", { name: "Horizon" }).click();
  await expect(win.locator("h1")).toHaveText("Horizon");
  await expect(win.getByRole("tab", { selected: true })).toHaveText("Horizon");

  // The renderer sees named calls only, and nothing of Node or Electron.
  expect(
    await win.evaluate(() => ({
      api: Object.keys(window.terminus).sort(),
      require: typeof (globalThis as { require?: unknown }).require,
      process: typeof (globalThis as { process?: unknown }).process,
    })),
  ).toEqual({
    api: [
      "applyOrientation",
      "buildImage",
      "clickEdge",
      "columnFrame",
      "columns",
      "connectScope",
      "createSite",
      "curate",
      "deleteSite",
      "disc",
      "disconnectScope",
      "discoverScopes",
      "editColumn",
      "fitColumns",
      "frameImage",
      "framePreview",
      "frames",
      "getState",
      "horizon",
      "image",
      "listSites",
      "openSite",
      "parkScope",
      "pickPhotos",
      "pointScope",
      "renameSite",
      "scopeStatus",
      "setSpin",
      "setSunMode",
      "setTab",
      "takeFrame",
    ],
    require: "undefined",
    process: "undefined",
  });

  const log = path.join(await app.evaluate(({ app }) => app.getPath("logs")), "sidecar.log");
  const before = readFileSync(log, "utf8").length;
  await app.close();
  await expect
    .poll(() => readFileSync(log, "utf8").slice(before))
    .toContain("park: no scope linked");
});

test("closing warns about a telescope left open, and 'It is closed' clears it", async () => {
  const data = mkdtempSync(path.join(os.tmpdir(), "terminus-open-"));
  const note = path.join(data, "sites", "telescope-open-10.5.2.65");
  const seen = path.join(data, "seen");
  const app = await electron.launch({ args: [appDir, `--user-data-dir=${data}`] });
  await expect((await app.firstWindow()).locator("footer")).toContainText("scope: none");
  await app.evaluate(({ dialog }, seen) => {
    dialog.showMessageBox = (async (o: { detail: string }) => {
      process.getBuiltinModule("node:fs").writeFileSync(seen, o.detail);
      return { response: 0, checkboxChecked: false };
    }) as unknown as typeof dialog.showMessageBox;
  }, seen);
  writeFileSync(note, "");
  await app.close();
  expect(readFileSync(seen, "utf8")).toContain("10.5.2.65");
  expect(existsSync(note)).toBe(false);
  rmSync(data, { recursive: true, force: true });
});

test("--dev: dev-snap attaches over CDP, clicks, and saves a screenshot and /dev/state", async () => {
  const app = await electron.launch({ args: [appDir, "--dev"] });
  try {
    await app.firstWindow();
    const out = mkdtempSync(path.join(os.tmpdir(), "terminus-snap-"));
    await promisify(execFile)(
      process.execPath,
      ["scripts/dev-snap.mjs", "--click", "text=Fit", "--out", out],
      { cwd: appDir, timeout: 30_000 },
    );
    const state = JSON.parse(readFileSync(path.join(out, "state.json"), "utf8"));
    expect(state.tab).toBe("fit");
    expect(state.log.some((l: string) => l.includes("tab -> fit"))).toBe(true);
    expect(readFileSync(path.join(out, "screenshot.png")).subarray(1, 4).toString()).toBe("PNG");
  } finally {
    await app.close();
  }
});

test("stage 1: open a built site, see its panorama and disc, spin it, read the fit tab", async () => {
  const app = await electron.launch({ args: [appDir] });
  const sites = path.join(await app.evaluate(({ app }) => app.getPath("userData")), "sites");
  const site = path.join(sites, "site-fixture");
  rmSync(site, { recursive: true, force: true });
  cpSync(path.join(__dirname, "fixtures", "site-fixture"), site, { recursive: true });
  try {
    const win = await app.firstWindow();
    await win.reload(); // pick up the site copied in after launch
    await win.getByLabel("Site").selectOption("site-fixture");
    await expect(win.locator("footer")).toContainText("site: site-fixture");

    await win.getByRole("tab", { name: "Panorama" }).click();
    await expect(win.locator("img.pano")).toBeVisible();

    await win.getByRole("tab", { name: "Horizon" }).click();
    await expect(win.locator(".disc .rotor img").first()).toBeVisible(); // the reprojected photo
    // The actual horizon is the sky's outline (a raster); planning is one line.
    await expect(win.locator(".disc .rotor img.outline")).toBeVisible();
    expect(await win.locator("polygon.pl").getAttribute("points")).toMatch(
      /^[\d.]+,[\d.]+( [\d.]+,[\d.]+){359}$/,
    );
    await expect(win.locator("line.pk, polygon.hz")).toHaveCount(0);
    await expect(win.locator("text.cd")).toHaveText(["N", "E", "S", "W"]);
    await expect(win.getByText("UNORIENTED")).toBeVisible();

    const slider = win.getByRole("slider");
    await slider.fill("90");
    await slider.dispatchEvent("change");
    await expect(win.locator(".rotor")).toHaveAttribute("style", /rotate\(90deg\)/);
    expect(await win.evaluate(() => window.terminus.getState().then((s) => s.spin))).toBe(90);

    await win.getByRole("tab", { name: "Fit" }).click();
    await expect(win.getByText("No telescope fit for this site yet")).toBeVisible();
  } finally {
    await app.close();
    rmSync(site, { recursive: true, force: true });
  }
});

test("stage 3: the Fit tab edits telescope columns and shows their frames", async () => {
  const app = await electron.launch({ args: [appDir] });
  const sites = path.join(await app.evaluate(({ app }) => app.getPath("userData")), "sites");
  const site = path.join(sites, "site-fixture");
  rmSync(site, { recursive: true, force: true });
  cpSync(path.join(__dirname, "fixtures", "site-fixture"), site, { recursive: true });
  cpSync(path.join(__dirname, "fixtures", "scope-columns"), path.join(site, "scope"), {
    recursive: true,
  });
  try {
    const win = await app.firstWindow();
    await win.reload();
    await win.getByLabel("Site").selectOption("site-fixture");
    await win.getByRole("tab", { name: "Fit" }).click();
    await expect(win.locator("table.columns tbody tr")).toHaveCount(6);
    await expect(win.getByText(/yaw 29.75°/)).toBeVisible();
    await expect(win.locator("table.columns tfoot")).toContainText("6 fitted");

    // A real local refit, through the sidecar.
    await win.getByRole("checkbox", { name: "Use az 320 in the fit" }).click();
    await expect(win.locator("table.columns tfoot")).toContainText("5 fitted");

    await win.getByRole("button", { name: "3 frames" }).click();
    await expect(win.locator(".column-strip img")).toHaveCount(3);
    await expect(win.locator(".column-strip figcaption").first()).toContainText("100% sky");
  } finally {
    await app.close();
    rmSync(site, { recursive: true, force: true });
  }
});
