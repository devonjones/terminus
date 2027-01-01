// Start, talk to and stop the Python sidecar (python -m terminus.server).
import { spawn, type ChildProcess } from "node:child_process";
import { createWriteStream } from "node:fs";
import { createInterface } from "node:readline";
import type { AppState } from "../src/api/types";

export interface Sidecar {
  url: string;
  token: string;
  version: string;
  proc: ChildProcess;
}

export interface StartOptions {
  command: string;
  args: string[];
  cwd?: string;
  logPath: string;
  expectedVersion: string;
  timeoutMs?: number;
}

// The sidecar's first stdout line is {"port", "token"}. Each failure gets its own
// message: not installed (spawn error), refused to start (exit), stuck (timeout),
// or printed something else (bad line).
function hello(proc: ChildProcess, command: string, timeoutMs: number) {
  return new Promise<{ port: number; token: string }>((resolve, reject) => {
    const fail = (msg: string) => (clearTimeout(timer), reject(new Error(msg)));
    const timer = setTimeout(
      fail,
      timeoutMs,
      `the engine did not start within ${timeoutMs / 1000} s`,
    );
    proc.once("error", (e) => fail(`could not run ${command}: ${e.message}`));
    proc.once("exit", (code, signal) =>
      fail(`the engine exited (${signal ?? `code ${code}`}) before starting`),
    );
    createInterface({ input: proc.stdout! }).once("line", (line) => {
      clearTimeout(timer);
      let hi: { port?: unknown; token?: unknown } | null = null;
      try {
        hi = JSON.parse(line);
      } catch {
        // reported below with the line itself
      }
      if (typeof hi?.port === "number" && typeof hi.token === "string")
        resolve({ port: hi.port, token: hi.token });
      else fail(`the engine's startup line was not {port, token}: ${line.slice(0, 200)}`);
    });
  });
}

// fetch's own message ("fetch failed") hides the reason; its cause carries it.
async function call(url: string, init: RequestInit): Promise<Response> {
  try {
    return await fetch(url, init);
  } catch (e) {
    const cause = (e as Error & { cause?: Error }).cause?.message;
    throw new Error(cause ? `${(e as Error).message}: ${cause}` : (e as Error).message, {
      cause: e,
    });
  }
}

export async function request<T = unknown>(
  sc: Pick<Sidecar, "url" | "token">,
  path: string,
  body?: unknown,
  timeoutMs = 10_000,
): Promise<T> {
  const res = await call(sc.url + path, {
    method: body === undefined ? "GET" : "POST",
    headers: { Authorization: `Bearer ${sc.token}`, "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
    signal: AbortSignal.timeout(timeoutMs),
  });
  if (!res.ok) {
    const err = await res.json().catch(() => null);
    throw new Error(`engine ${path}: ${res.status} ${err?.error ?? ""}`.trim());
  }
  return res.json();
}

// A site view: JSON or image bytes, or null when the site has nothing there yet
// (204). A 404 is a wrong route and throws like any other error.
export async function view(
  sc: Pick<Sidecar, "url" | "token">,
  path: string,
): Promise<unknown | Uint8Array | null> {
  const res = await call(sc.url + path, {
    headers: { Authorization: `Bearer ${sc.token}` },
    signal: AbortSignal.timeout(60_000), // reprojecting the disc photo takes a moment
  });
  if (res.status === 204) return null;
  if (!res.ok) {
    const err = await res.json().catch(() => null);
    throw new Error(`engine ${path}: ${res.status} ${err?.error ?? ""}`.trim());
  }
  if (res.headers.get("Content-Type") === "application/json") return res.json();
  return new Uint8Array(await res.arrayBuffer());
}

export async function startSidecar(o: StartOptions): Promise<Sidecar> {
  const proc = spawn(o.command, o.args, { cwd: o.cwd, stdio: "pipe", windowsHide: true });
  const log = createWriteStream(o.logPath, { flags: "a" });
  log.on("error", (e) => console.error(`terminus: cannot write ${o.logPath}: ${e.message}`));
  proc.stderr!.pipe(log);
  // EPIPE if the sidecar is already gone when we close stdin; its exit says why.
  proc.stdin!.on("error", (e) => console.error(`terminus: engine stdin: ${e.message}`));
  try {
    const { port, token } = await hello(proc, o.command, o.timeoutMs ?? 30_000);
    const url = `http://127.0.0.1:${port}`;
    const { version } = await request<{ version: string }>({ url, token }, "/health");
    if (version !== o.expectedVersion)
      throw new Error(`engine version ${version} does not match app version ${o.expectedVersion}`);
    return { url, token, version, proc };
  } catch (e) {
    proc.kill();
    throw e;
  }
}

// What the human said about the telescope: in direct sun, or in shade. Said on the
// sidecar's stdin and never over HTTP, so that no API caller can lift the Sun rule.
export async function setSunMode(sc: Sidecar, mode: "sun" | "shade"): Promise<AppState> {
  sc.proc.stdin!.write(`${mode}\n`);
  for (let i = 0; i < 50; i++) {
    const st = await request<AppState>(sc, "/state");
    if (st.sun_mode === mode) return st;
    await new Promise((r) => setTimeout(r, 100));
  }
  throw new Error(`the engine did not switch to in ${mode}`);
}

// Close stdin: the sidecar parks and exits. Kill only if it has not gone within
// graceMs. On Windows that kill skips the park, so it is the last resort.
export async function stopSidecar(proc: ChildProcess, graceMs = 5_000): Promise<void> {
  if (proc.exitCode !== null || proc.signalCode !== null) return;
  const exited = new Promise((r) => proc.once("exit", r));
  proc.stdin!.end();
  let timer: NodeJS.Timeout | undefined;
  const timeout = new Promise((r) => (timer = setTimeout(r, graceMs, "timeout")));
  const winner = await Promise.race([exited, timeout]);
  clearTimeout(timer);
  if (winner === "timeout") {
    console.error(
      `terminus: engine did not exit within ${graceMs} ms of stdin closing; killing it`,
    );
    proc.kill();
  }
}
