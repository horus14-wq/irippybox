/** Async Node.js client for the local irippybox CLI. */
import { randomBytes } from "node:crypto";
import { basename, resolve } from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { aborted, invoke, IrippyboxError, languageArgs, routeLabel, timeout, TimeoutError } from "./cli.ts";
import type { CallOptions, Language, RequestOptions } from "./cli.ts";
import type {
  AuditReply, CellReply, DescriptionReply, DoctorReply, Failure, FinishedJob, InspectReply, JobReply,
  JobsReply, LanguagesReply, LinesReply, ReadReply, ReceiptReply, Reply, ResumeReply, RouteReply, SharedReceipt,
  VerifyReply, WaitedVerifyReply,
} from "./replies.ts";

export { IrippyboxError, TimeoutError };
export type { CallOptions, Language, RequestOptions };
export type * from "./replies.ts";

export const VERSION = "0.9.0-rc.7";
const MAX_WAIT_MS = 5_000;

export interface SessionOptions {
  /** Omit for a unique session. Supplying a name attaches to shared state. */
  name?: string;
  cwd?: string;
  /** Defaults to IRIPPYBOX_BIN, then irippybox on PATH. */
  binary?: string;
  /** Stop on close. Defaults to true for generated names only. */
  autoStop?: boolean;
  /** Per CLI invocation in milliseconds, default 30,000. */
  timeoutMs?: number;
  /** Complete child environment, defaulting to a snapshot of process.env. */
  env?: Readonly<Record<string, string | undefined>>;
}

export interface KernelOptions extends CallOptions {
  /** Defaults to Python. JavaScript and TypeScript share one kernel. */
  language?: Language;
}

export interface StartOptions extends CallOptions {
  /** A registered route label. Never pass a producer grant here. */
  route?: string;
}
/** Pass an explicit run ID to require server-side identity checking. */
export type JobTarget = number | { id: number; runId: string };
export interface StreamOptions extends CallOptions {
  stderr?: boolean;
}
export interface ResultOptions extends StreamOptions {
  /** Only for summaries on a CLI that advertised max_wait_ms. Prefer Job.wait(). */
  waitMs?: number;
  tail?: number;
  grep?: string;
  start?: number;
  end?: number;
  offset?: number;
  limit?: number;
}
export type ResultReply<O extends ResultOptions> =
  O extends { offset: number } ? ReadReply :
  O extends { tail: number } | { grep: string } | { start: number } | { end: number } | { stderr: true } ? LinesReply :
  JobReply;

export interface VerifyOptions extends CallOptions {
  wait?: boolean;
  fresh?: boolean;
  show?: boolean;
}
export interface HandoffOptions extends CallOptions {
  nextAction?: string;
  evidence?: string | readonly string[];
  decisions?: string | readonly string[];
  openQuestions?: string | readonly string[];
}

function integer(value: number, field: string, min = 0, max = Number.MAX_SAFE_INTEGER): string {
  if (!Number.isSafeInteger(value) || value < min || value > max) {
    throw new RangeError(`${field} must be an integer between ${min} and ${max}`);
  }
  return String(value);
}

function string(value: string, field: string): string {
  if (typeof value !== "string") throw new TypeError(`${field} must be a string`);
  return value;
}

function jobId(id: number): string {
  return integer(id, "job id", 1);
}

function validRunId(value: unknown): value is string {
  return typeof value === "string" && /^[A-Za-z0-9_.-]{1,64}$/.test(value) && !/^[0-9a-f]{64}$/i.test(value);
}

function runChanged(): Failure {
  return { ok: false, error_code: "run_changed", text: "job run_id changed" };
}

function jobArgs(target: JobTarget): string[] {
  if (typeof target === "number") return [jobId(target)];
  if (!validRunId(target.runId)) throw new TypeError("invalid job run ID");
  return [jobId(target.id), `--run-id=${target.runId}`];
}

function checked<T extends Reply>(command: string, reply: T): Extract<T, { ok: true }> {
  if (!reply.ok) throw new IrippyboxError(`irippybox ${command} failed`, reply);
  return reply as Extract<T, { ok: true }>;
}

/** A session starts lazily. Close the handle when finished or use withSession. */
export class Session {
  readonly name: string;
  readonly binary: string;
  readonly cwd: string;
  readonly autoStop: boolean;
  readonly timeoutMs: number;
  readonly #env: NodeJS.ProcessEnv;
  readonly #pending = new Set<Promise<Reply>>();
  #ending?: Promise<Reply>;
  #closed = false;
  #stopped = false;
  #used = false;

  constructor(options: SessionOptions = {}) {
    const generated = options.name === undefined;
    this.name = generated ? `sdk_${randomBytes(12).toString("hex")}` : string(options.name!, "name");
    if (!/^[A-Za-z0-9_.-]{1,48}$/.test(this.name)) {
      throw new TypeError("session name must contain 1–48 ASCII letters, digits or -_.");
    }
    this.#env = { ...(options.env ?? process.env) };
    this.cwd = resolve(options.cwd ?? ".");
    const binary = options.binary ?? (this.#env.IRIPPYBOX_BIN || "irippybox");
    this.binary = binary === basename(binary) ? binary : resolve(binary);
    this.autoStop = options.autoStop ?? generated;
    this.timeoutMs = timeout(options.timeoutMs ?? 30_000);
  }

  async #call<T extends Reply>(command: string, args: readonly string[], options: RequestOptions): Promise<T> {
    if (this.#closed || this.#ending) throw new IrippyboxError("session is closed");
    const pending = invoke(this, this.#env, command, args, options, () => { this.#used = true; });
    this.#pending.add(pending);
    try {
      return await pending as T;
    } finally {
      this.#pending.delete(pending);
    }
  }

  /** Low-level JSON access. Use executeResult and route for sensitive stdin. */
  async request(
    command: string, args: readonly string[] = [], options: RequestOptions = {},
  ): Promise<Reply & Record<string, unknown>> {
    if (!/^[a-z]+$/.test(command)) throw new TypeError("expected an irippybox command");
    if (command === "bg") {
      for (const [i, arg] of args.entries()) {
        if (arg === "--") break;
        if (arg === "--route") routeLabel(args[i + 1]!);
        if (arg.startsWith("--route=")) routeLabel(arg.slice(8));
      }
    }
    return this.#call(command, args, options);
  }

  /** Return the cell text or throw on a failed cell. */
  async execute(code: string, options: KernelOptions = {}): Promise<string> {
    return checked("exec", await this.executeResult(code, options)).text;
  }

  async executeResult(code: string, options: KernelOptions = {}): Promise<CellReply> {
    return this.#call("exec", [...languageArgs(options.language), "-"], { ...options, stdin: string(code, "code") });
  }

  async inspect(name?: string, options: KernelOptions = {}): Promise<InspectReply> {
    const args = languageArgs(options.language);
    if (name !== undefined) args.push("--", name);
    return this.#call("inspect", args, options);
  }

  doctor(options: CallOptions = {}): Promise<DoctorReply> {
    return this.#call("doctor", [], options);
  }

  /** Check one or all runtimes without starting a kernel or installing packages. */
  async languages(options: KernelOptions = {}): Promise<LanguagesReply> {
    const args = options.language === undefined ? ["--languages"]
      : options.language === "python" ? ["--lang", "python"] : languageArgs(options.language);
    return this.#call("doctor", args, options);
  }

  sessions(options: CallOptions = {}): Promise<Reply<{ sessions: string[] }>> {
    return this.#call("sessions", [], options);
  }

  /** Run a trusted workspace Python recipe with literal arguments. */
  run(recipe: string, args: readonly string[] = [], options: CallOptions = {}): Promise<CellReply> {
    return this.#call("run", ["--", recipe, ...args], options);
  }

  jobs(options: CallOptions = {}): Promise<JobsReply> {
    return this.#call("jobs", [], options);
  }

  /** Submit a trusted shell command and return the supervisor reply. */
  async bg(command: string, options: StartOptions = {}): Promise<JobReply> {
    const args = options.route === undefined ? [] : [`--route=${routeLabel(options.route)}`];
    const reply = await this.#call<JobReply>("bg", [...args, "--", string(command, "command")], options);
    if (reply.ok && reply.run_id_guard === true && !validRunId(reply.run_id)) {
      throw new IrippyboxError("irippybox returned an invalid job run ID");
    }
    return reply;
  }

  /** Start a job, throwing immediately if the supervisor refuses it. */
  async start(command: string, options: StartOptions = {}): Promise<Job> {
    const { id, run_id, run_id_guard } = checked("bg", await this.bg(command, options));
    if (!Number.isSafeInteger(id) || id < 1) throw new IrippyboxError("irippybox returned an invalid job ID");
    if (!validRunId(run_id)) throw new IrippyboxError("irippybox returned an invalid job run ID");
    return new Job(this, id, run_id, run_id_guard);
  }

  /** Attach a local handle without starting another process or job. */
  job(id: number, runId?: string): Job {
    return new Job(this, id, runId);
  }

  async result<O extends ResultOptions = ResultOptions>(target: JobTarget, options?: O): Promise<ResultReply<O>> {
    const { tail, grep, start, end, offset, limit, stderr, waitMs } = options ?? {};
    const modes = [tail !== undefined, grep !== undefined, start !== undefined || end !== undefined, offset !== undefined];
    if (modes.filter(Boolean).length > 1 || (limit !== undefined && offset === undefined)) {
      throw new TypeError("choose one of tail, grep, line range or offset with optional limit");
    }
    const args = jobArgs(target);
    if (waitMs !== undefined) {
      if (modes.some(Boolean) || stderr) throw new TypeError("waitMs requires a job summary");
      args.push("--wait-ms", integer(waitMs, "waitMs", 1, MAX_WAIT_MS));
    }
    if (tail !== undefined) args.push("--tail", integer(tail, "tail"));
    if (grep !== undefined) args.push(`--grep=${string(grep, "grep")}`);
    if (start !== undefined) args.push("--start", integer(start, "start", 1));
    if (end !== undefined) args.push("--end", integer(end, "end", 1));
    if (offset !== undefined) args.push("--offset", integer(offset, "offset"));
    if (limit !== undefined) args.push("--limit", integer(limit, "limit", 1, 65_536));
    if (stderr) args.push("--stderr");
    return this.#call("result", args, options ?? {});
  }

  async cancel(target: JobTarget, options: CallOptions = {}): Promise<Reply<{ id: number }>> {
    return this.#call("cancel", jobArgs(target), options);
  }

  async receipt(target: JobTarget, options: CallOptions = {}): Promise<ReceiptReply> {
    const reply = await this.#call<ReceiptReply>("receipt", jobArgs(target), options);
    if (!reply.ok) {
      if ("receipt" in reply) throw new IrippyboxError("irippybox returned a receipt on failure");
      return reply;
    }
    // Reject mixed identities before exposing evidence or binding an unbound handle.
    const id = typeof target === "number" ? target : target.id;
    if (reply.id !== id || !validRunId(reply.run_id)
        || reply.receipt?.job_id !== id || reply.receipt.run_id !== reply.run_id) {
      throw new IrippyboxError("irippybox returned an invalid job receipt");
    }
    if (typeof target !== "number" && target.runId !== reply.run_id) return runChanged();
    return reply;
  }

  verify(recipe: string, options: VerifyOptions & { show: true }): Promise<DescriptionReply>;
  verify(recipe: string, options: VerifyOptions & { wait: true }): Promise<WaitedVerifyReply>;
  verify(recipe: string, options?: VerifyOptions & { show?: false }): Promise<VerifyReply>;
  verify(recipe: string, options: VerifyOptions): Promise<VerifyReply | DescriptionReply>;
  async verify(recipe: string, options: VerifyOptions = {}): Promise<VerifyReply | DescriptionReply> {
    if (options.show && (options.wait || options.fresh)) {
      throw new TypeError("show cannot be combined with wait or fresh");
    }
    const args = [];
    if (options.wait) args.push("--wait");
    if (options.fresh) args.push("--fresh");
    if (options.show) args.push("--show");
    return this.#call("verify", [...args, "--", recipe], options);
  }

  describe(recipe: string, options: CallOptions = {}): Promise<DescriptionReply> {
    return this.verify(recipe, { ...options, show: true });
  }

  progress(message: string, options: CallOptions = {}): Promise<Reply<{ persistent: boolean }>> {
    return this.#call("progress", ["--", message], options);
  }

  async handoff(summary: string, options: HandoffOptions = {}): Promise<Reply<{ persistent: boolean }>> {
    const args = [];
    if (options.nextAction !== undefined) args.push(`--next=${string(options.nextAction, "nextAction")}`);
    for (const [field, flag] of [
      ["evidence", "evidence"], ["decisions", "decision"], ["openQuestions", "question"],
    ] as const) {
      const items = options[field] ?? [];
      const list = typeof items === "string" ? [items] : items;
      if (!Array.isArray(list)) throw new TypeError(`${field} must be a string or an array of strings`);
      for (const value of list) args.push(`--${flag}=${string(value, field)}`);
    }
    return this.#call("handoff", [...args, "--", string(summary, "summary")], options);
  }

  resume(options: CallOptions = {}): Promise<ResumeReply> {
    return this.#call("resume", [], options);
  }

  /** Give one live session access to a compact receipt for up to a day. */
  async share(target: JobTarget, to: string, options: CallOptions & { ttlSeconds?: number } = {}): Promise<string> {
    const ttl = integer(options.ttlSeconds ?? 600, "ttlSeconds", 1, 86_400);
    const args = [...jobArgs(target), `--to=${string(to, "to")}`, "--ttl", ttl];
    const reply = await this.#call<Reply<{ reference: string }>>("share", args, options);
    const { reference } = checked("share", reply);
    if (typeof reference !== "string" || !reference) throw new IrippyboxError("irippybox returned no reference");
    return reference;
  }

  openResult(reference: string, options: CallOptions = {}): Promise<Reply<{ receipt: SharedReceipt }>> {
    return this.#call("open", ["--", reference], options);
  }

  revoke(reference: string, options: CallOptions = {}): Promise<Reply> {
    return this.#call("revoke", ["--", reference], options);
  }

  audit(options: CallOptions = {}): Promise<AuditReply> {
    return this.#call("audit", [], options);
  }

  /** Register a producer grant through the CLI's stdin pipe. */
  async route(label: string, grant: string, options: CallOptions = {}): Promise<RouteReply> {
    return this.#call("route", ["--", routeLabel(label)], { ...options, stdin: grant });
  }

  /** Interrupt the selected kernel's active cell, which can belong to another client. Defaults to Python. */
  async interrupt(options: KernelOptions = {}): Promise<Reply> {
    return this.#call("interrupt", languageArgs(options.language), options);
  }

  /** Clear the selected kernel's variables. JavaScript and TypeScript reset together. */
  async reset(options: KernelOptions = {}): Promise<Reply> {
    return this.#call("reset", languageArgs(options.language), options);
  }

  #finish(stop: boolean, options: CallOptions): Promise<Reply> {
    if (this.#closed) return Promise.resolve({ ok: true, text: "Session already closed" });
    if (this.#ending) return this.#ending;
    this.#ending = Promise.allSettled(this.#pending).then(async () => {
      const reply: Reply = stop ? await invoke(this, this.#env, "stop", [], options)
        : { ok: true, text: "Session handle closed" };
      this.#closed = reply.ok || reply.error_code === "no_session"
        || (reply.error_code === undefined && reply.text.startsWith("no active session "));
      this.#stopped = stop && this.#closed;
      return reply;
    }).finally(() => { this.#ending = undefined; });
    return this.#ending;
  }

  /** Explicitly stop even a named session, affecting every connected client. */
  async stop(options: CallOptions = {}): Promise<Reply> {
    const reply = await this.#finish(true, options);
    if (reply.ok && !this.#stopped) throw new IrippyboxError("session handle was closed without stopping the session");
    return reply;
  }

  /** Close once, waiting for in-flight CLI calls and respecting autoStop. */
  async close(): Promise<void> {
    const reply = await this.#finish(this.autoStop && this.#used, {});
    if (!this.#closed) checked("stop", reply);
  }
}

/** A job ID scoped to one session. Methods fetch fresh data from the supervisor. */
export class Job {
  readonly id: number;
  readonly #session: Session;
  #runId?: string;
  #guarded: boolean;

  constructor(session: Session, id: number, runId?: string, guarded = false) {
    jobId(id);
    if ((guarded || runId !== undefined) && !validRunId(runId)) throw new TypeError("invalid job run ID");
    this.id = id;
    this.#session = session;
    this.#runId = runId;
    this.#guarded = guarded === true;
  }

  /** Save the run ID too when reconnecting across a possible session restart. */
  get runId(): string | undefined {
    return this.#runId;
  }

  #target(): JobTarget {
    if (!this.#guarded) return this.id;
    if (!this.#runId) throw new IrippyboxError("guarded job has no run ID");
    return { id: this.id, runId: this.#runId };
  }

  #observe<T extends JobReply>(reply: T): T | Failure {
    if (!reply.ok) return reply;
    if (reply.id !== this.id || !validRunId(reply.run_id)) {
      throw new IrippyboxError("irippybox returned an invalid job result");
    }
    this.#runId ??= reply.run_id;
    if (reply.run_id !== this.#runId) return runChanged();
    this.#guarded ||= reply.run_id_guard === true;
    return reply;
  }

  /** Wait for any terminal status. Omit the deadline for an unbounded wait.
   * A timeout or abort leaves the job running. Use cancel() to stop it. */
  async wait(timeoutMs?: number, options: { signal?: AbortSignal } = {}): Promise<FinishedJob> {
    if (timeoutMs === 0) throw new TimeoutError(`job ${this.id} wait timed out`);
    const deadline = timeoutMs === undefined ? Infinity : performance.now() + timeout(timeoutMs);
    const { signal } = options;
    let advertised = 0;
    let backoff = 100;
    while (true) {
      const started = performance.now();
      const timeLeft = Math.ceil(deadline - started);
      const budget = Math.min(this.#session.timeoutMs, timeLeft);
      if (budget <= 0) throw new TimeoutError(`job ${this.id} wait timed out`);
      // Leave time for CLI startup and delivery even on a short final call.
      const waitMs = Math.min(advertised, Math.floor(budget / 2));
      let reply: JobReply;
      try {
        reply = await this.result({ timeoutMs: budget, waitMs: waitMs || undefined, signal });
      } catch (error) {
        if (error instanceof TimeoutError && budget === timeLeft) throw new TimeoutError(`job ${this.id} wait timed out`);
        throw error;
      }
      const result = checked("result", reply);
      if ((result.returncode !== null && !Number.isInteger(result.returncode))
          || !["running", "completed", "failed", "cancelled", "interrupted"].includes(result.status)) {
        throw new IrippyboxError("irippybox returned an invalid job result");
      }
      if (result.status !== "running") return result as FinishedJob;

      const limit = result.max_wait_ms;
      let pause = 0;
      if (limit !== undefined && Number.isSafeInteger(limit) && limit > 0) {
        // Throttle repeated early wakeups. The first negotiated wait starts immediately.
        if (advertised) pause = 100 - (performance.now() - started);
        advertised = Math.min(limit, MAX_WAIT_MS);
        backoff = 100;
      } else {
        advertised = 0;
        pause = backoff;
        backoff = Math.min(1_000, backoff * 2);
      }
      const remaining = deadline - performance.now();
      if (pause > 0 && remaining > 0) {
        try {
          await delay(Math.min(pause, remaining), undefined, { signal });
        } catch (error) {
          if (signal?.aborted) throw aborted();
          throw error;
        }
      }
    }
  }

  async result<O extends ResultOptions = ResultOptions>(options?: O): Promise<ResultReply<O>> {
    return this.#observe(await this.#session.result(this.#target(), options)) as ResultReply<O>;
  }

  tail(n = 20, options: StreamOptions = {}): Promise<LinesReply> {
    return this.result({ ...options, tail: n });
  }

  grep(pattern: string, options: StreamOptions = {}): Promise<LinesReply> {
    return this.result({ ...options, grep: pattern });
  }

  /** One-based line numbers, inclusive at both ends. */
  lines(start = 1, end?: number, options: StreamOptions = {}): Promise<LinesReply> {
    return this.result({ ...options, start, end });
  }

  /** Read at most 65,536 bytes. Check gap before advancing to next_offset. */
  read(offset = 0, options: StreamOptions & { limit?: number } = {}): Promise<ReadReply> {
    return this.result({ ...options, offset });
  }

  async receipt(options: CallOptions = {}): Promise<ReceiptReply> {
    return this.#observe(await this.#session.receipt(this.#target(), options));
  }

  /** Check an already bound handle before mutation on older CLIs. */
  async #preflight(options: CallOptions): Promise<Failure | undefined> {
    if (this.#runId !== undefined && !this.#guarded) {
      const snapshot = await this.result(options);
      if (!snapshot.ok) return snapshot;
    }
  }

  async cancel(options: CallOptions = {}): Promise<Reply<{ id: number }>> {
    const failure = await this.#preflight(options);
    return failure ?? this.#session.cancel(this.#target(), options);
  }

  async share(to: string, options: CallOptions & { ttlSeconds?: number } = {}): Promise<string> {
    const failure = await this.#preflight(options);
    if (failure) throw new IrippyboxError("irippybox share failed", failure);
    return this.#session.share(this.#target(), to, options);
  }
}

/** Run a callback and close the session on success or failure. */
export async function withSession<T>(
  run: (session: Session) => T | Promise<T>, options: SessionOptions = {},
): Promise<T> {
  const session = new Session(options);
  let result: T;
  try {
    result = await run(session);
  } catch (cause) {
    try {
      await session.close();
    } catch (cleanup) {
      throw new AggregateError([cause, cleanup], "session operation and cleanup both failed");
    }
    throw cause;
  }
  await session.close();
  return result;
}
