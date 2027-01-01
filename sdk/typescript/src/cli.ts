import { execFile } from "node:child_process";
import { ERROR_CODES, type ErrorCode, type Failure, type Reply } from "./replies.ts";

/** An application failure from a checked operation, or a CLI transport error. */
export class IrippyboxError extends Error {
  override name = "IrippyboxError";
  readonly #reply?: Failure;
  readonly #code?: ErrorCode;

  constructor(message: string, reply?: Failure) {
    const code = ERROR_CODES.find((value) => value === reply?.error_code);
    super(code ? `${message} (${code})` : message);
    this.#reply = reply;
    this.#code = code;
  }

  /** A recognized CLI error code, safe to display without the reply text. */
  get errorCode(): ErrorCode | undefined {
    return this.#code;
  }

  /** Read explicitly. CLI text can contain source, output and other private data. */
  get reply(): Failure | undefined {
    return this.#reply;
  }
}

/** A deadline expired. A submitted job can still be running. */
export class TimeoutError extends IrippyboxError {
  override name = "TimeoutError";
}

export interface CallOptions {
  /** Per CLI invocation, in milliseconds. */
  timeoutMs?: number;
  /** Abort just this invocation, without interrupting other sessions or jobs. */
  signal?: AbortSignal;
}

const languages = ["python", "javascript", "typescript", "js", "ts", "julia", "rust", "go", "mojo"] as const;
export type Language = typeof languages[number];

export function languageArgs(language?: Language): string[] {
  if (language === undefined || language === "python") return [];
  if (!languages.includes(language)) throw new TypeError("unknown irippybox language");
  return ["--lang", language];
}

export interface RequestOptions extends CallOptions {
  stdin?: string;
}

export interface Client {
  binary: string;
  cwd: string;
  name: string;
  timeoutMs: number;
}

export function timeout(value: number): number {
  if (!Number.isInteger(value) || value <= 0 || value > 2_147_483_647) {
    throw new RangeError("timeoutMs must be a positive integer up to 2147483647");
  }
  return value;
}

export function routeLabel(value: string): string {
  if (typeof value !== "string") throw new TypeError("route label must be a string");
  if (/^[0-9a-f]{64}$/i.test(value.trim())) {
    throw new TypeError("route label looks like a producer grant");
  }
  if (!/^[A-Za-z0-9_.:-]{1,64}$/.test(value)) {
    throw new TypeError("expected 1–64 ASCII letters, digits or -_.: in a route label");
  }
  return value;
}

const MAX_BYTES = 8 * 1024 * 1024;

export function aborted(): DOMException {
  return new DOMException("irippybox request aborted", "AbortError");
}

function decode(stdout: string, command: string): Reply {
  let value: unknown;
  try {
    value = JSON.parse(stdout);
  } catch {
    // JSON.parse errors can contain input fragments. Never attach the original
    // exception, stdout, stderr or the subprocess error to a public error.
    throw new IrippyboxError(`irippybox returned no valid JSON for ${command}`);
  }
  if (!value || typeof value !== "object" || !("ok" in value) || typeof value.ok !== "boolean"
      || !("text" in value) || typeof value.text !== "string") {
    throw new IrippyboxError("irippybox returned an invalid reply");
  }
  // Check the decoded form too, in case a faulty CLI escaped an echoed secret.
  if (command === "route" && /[0-9a-f]{64}/i.test(JSON.stringify(value))) {
    throw new IrippyboxError("irippybox returned sensitive route data");
  }
  return value as Reply;
}

export async function invoke(
  client: Client,
  env: Readonly<Record<string, string | undefined>>,
  command: string,
  args: readonly string[],
  { stdin, signal, timeoutMs = client.timeoutMs }: RequestOptions,
  onLaunch?: () => void,
): Promise<Reply> {
  if (signal?.aborted) throw aborted();
  if (stdin !== undefined && typeof stdin !== "string") throw new TypeError("stdin must be a string");
  if (command === "exec") {
    const selected = args.length === 3 && args[0] === "--lang" && languages.some(name => args[1] === name);
    if ((args.length !== 1 && !selected) || args.at(-1) !== "-" || stdin === undefined) {
      throw new TypeError("send cell source on stdin using exec -");
    }
  }
  if (command === "route") {
    if (args.length !== 2 || args[0] !== "--" || !/^[0-9a-f]{64}$/.test(stdin?.trim() ?? "")) {
      throw new TypeError("route requires a label after -- and a producer grant on stdin");
    }
    routeLabel(args[1]!);
    stdin = stdin!.trim();
  }
  if (stdin !== undefined && Buffer.byteLength(stdin) >= MAX_BYTES) {
    throw new RangeError("irippybox CLI input must be less than 8 MiB");
  }
  const argv = [`--session=${client.name}`, "--json", command, ...args];
  const deadline = performance.now() + timeout(timeoutMs);
  const { stdout, failed } = await new Promise<{ stdout: string; failed: boolean }>((resolve, reject) => {
    let writeFailed = false;
    const timedOut = () => new TimeoutError(`irippybox ${command} timed out`);
    const child = execFile(client.binary, argv, {
      cwd: client.cwd,
      env,
      shell: false,
      encoding: "utf8",
      maxBuffer: MAX_BYTES,
      killSignal: "SIGKILL",
    }, (error, output) => {
      cleanup();
      if (performance.now() >= deadline) {
        reject(timedOut());
      } else if (error?.code === "ENOENT") {
        reject(new IrippyboxError("Cannot start irippybox (ENOENT). Check IRIPPYBOX_BIN, PATH and cwd."));
      } else if (error && error.code !== 1) {
        reject(new IrippyboxError(`irippybox CLI failed (${error.code ?? error.signal ?? "unknown"})`));
      } else if (writeFailed) {
        reject(new IrippyboxError("could not write to irippybox stdin"));
      } else {
        // CLI application failures use exit 1 and still have structured replies.
        resolve({ stdout: output, failed: error !== null });
      }
    });
    // execFile's own timeout can discard unread output yet report exit 0 if
    // the child already exited. Settle the request before closing its pipes.
    function terminate(reason: Error) {
      cleanup();
      reject(reason);
      child.stdin?.destroy();
      child.stdout?.destroy();
      child.stderr?.destroy();
      child.kill("SIGKILL");
    }
    const abort = () => terminate(aborted());
    const timer = setTimeout(() => terminate(timedOut()), Math.max(1, Math.ceil(deadline - performance.now())));
    function cleanup() {
      clearTimeout(timer);
      signal?.removeEventListener("abort", abort);
    }
    signal?.addEventListener("abort", abort, { once: true });
    if (child.pid !== undefined) onLaunch?.();
    // An early CLI exit can close the pipe while source is still being sent.
    child.stdin?.on("error", () => { writeFailed = true; });
    child.stdin?.end(stdin);
  });
  const reply = decode(stdout, command);
  if (failed && reply.ok) throw new IrippyboxError("irippybox CLI failed (exit 1 with a success reply)");
  return reply;
}
