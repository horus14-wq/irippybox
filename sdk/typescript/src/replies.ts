/** Machine-readable failure reasons supplied by the CLI when available. */
export const ERROR_CODES = [
  "job_not_found", "job_not_running", "busy", "no_session", "reference_unavailable",
  "cell_error", "interrupted", "worker_lost", "run_changed", "guard_unsupported",
] as const;
export type ErrorCode = typeof ERROR_CODES[number];

/** CLI JSON fields keep their wire spelling, including names such as returncode. */
export interface Failure {
  ok: false;
  text: string;
  error_code?: ErrorCode;
  state_lost?: boolean;
  interrupted?: boolean;
  session_note?: string;
  storage_error?: string;
  retry_after_ms?: number;
  output_limit_bytes?: number;
  output_shortfall_bytes?: number;
}

export interface Success {
  ok: true;
  text: string;
  storage_error?: string;
}

/** Check ok before using the fields specific to a successful command. */
export type Reply<T = unknown> = (Success & T) | Failure;
export type CellReply = Reply & {
  truncated?: boolean;
  interrupted?: boolean;
  state_lost?: boolean;
  session_note?: string;
};
export interface LanguageInfo {
  available: boolean;
  path?: string;
  version?: string;
  managed?: boolean;
  kernel?: string;
  adapter?: string;
  jupyter_client?: string;
  evcxr?: string;
  mojokernel?: string;
  ixgo?: string;
  packages?: string[];
  node?: string;
  node_version?: string;
  reason?: string;
  hint?: string;
}
export type LanguagesReply = Reply & { languages?: Record<string, LanguageInfo> };
export type InspectReply = Reply<{
  symbols?: { name: string; type: string; size: number | null }[];
  table?: {
    columns: string[];
    rows: (string | number | boolean | null)[][];
    total: number;
    truncated: boolean;
  };
}>;
export type DoctorReply = Reply<{
  python: string;
  interpreter: string;
  session: string;
  profile: string;
  max_active: number;
  state_dir: string | null;
  max_jobs: number;
  max_tasks: number;
  max_output_mb: number | null;
  job_ttl_secs: number | null;
  mairc: string | null;
  clients: { client: string; path: string; exists: boolean }[];
}>;

export type JobStatus = "running" | "completed" | "failed" | "cancelled" | "interrupted";

export interface JobInfo {
  id: number;
  run_id: string;
  /** The CLI can check a supplied run ID before reading or changing a job. */
  run_id_guard?: boolean;
  status: JobStatus;
  returncode: number | null;
  started_at: number;
  updated_at: number;
  finished_at: number | null;
  duration_ms: number | null;
  stdout_lines: number;
  stderr_lines: number;
  stdout_truncated: boolean;
  stderr_truncated: boolean;
  notice?: {
    route: string;
    state: "waiting" | "pending" | "delivered" | "gone" | "conflict" | "rejected" | "expired";
    update: string;
    report: string | null;
    attempts: number;
    at: number | null;
    deadline_ms: number;
  };
}

/** Running result summaries may advertise a bounded server-side wait. */
export type JobReply = Reply<JobInfo & { max_wait_ms?: number }>;
export type FinishedJob = Success & JobInfo & { status: Exclude<JobStatus, "running"> };
export type JobsReply = Reply<{
  jobs: JobInfo[];
  output_limit_bytes?: number;
  output_reserved_bytes?: number;
}>;

export type LinesReply = Reply<JobInfo & {
  lines: { line: number; text: string }[];
  /** Whether the requested selection is incomplete, independent of stream truncation. */
  selection_truncated: boolean;
}>;
export type ReadReply = Reply<JobInfo & {
  data_base64: string;
  offset: number;
  next_offset: number;
  total_bytes: number;
  gap: boolean;
  eof: boolean;
  partial_line: boolean;
}>;

export interface Recipe {
  name: string;
  digest: string;
  expected_checks: string[];
  input_fingerprint: string | null;
  source_revision: string | null;
  builtin: string | null;
}
export type DescriptionReply = Reply<{
  recipe: Recipe;
  command: string | string[];
  inputs: string[];
  builtin: string | null;
  reusable: boolean;
  eligible: boolean;
  joinable: boolean;
}>;

export interface StreamEvidence {
  bytes_observed: number;
  sha256: string | null;
  digest_state: "complete" | "partial" | "unavailable";
  capture_complete: boolean;
  retained_ranges: { start: number; end: number }[];
  gaps: { start: number; end: number }[];
}
export type Verdict = "passed" | "failed" | "incomplete" | null;
export interface Receipt {
  version: number;
  run_id: string;
  job_id: number;
  inputs: {
    recipe: (Recipe & { tool_versions: Record<string, string>; provenance: string }) | null;
    source_revision: string | null;
    working_tree: null;
    tool_versions: Record<string, string> | null;
    profile: string;
  };
  execution: {
    requested_action: string | null;
    command: string;
    working_directory: string;
    started_at: number;
    finished_at: number | null;
    status: JobStatus;
    returncode: number | null;
  };
  checks: {
    expected: string[] | null;
    run: number | null;
    passed: number | null;
    failed: number | null;
    skipped: number | null;
    missing?: number;
    observations?: Record<string, "passed" | "failed" | "skipped">;
    verdict: Verdict;
    source: string;
  };
  evidence: { stdout: StreamEvidence; stderr: StreamEvidence; result_ref: number };
  review: { producer: null; verifier: null };
  integrity: string;
}
export type ReceiptReply = Reply<JobInfo & { receipt: Receipt }>;

/** A failed verification can include a complete job and receipt even with ok=false. */
export type VerifyReply = ((Success & JobInfo) | (Failure & Partial<JobInfo>)) & {
  receipt?: Receipt;
  joined?: boolean;
  reused?: boolean;
};
export type WaitedVerifyReply = VerifyReply & ({ ok: false } | { ok: true; receipt: Receipt });

export interface Progress {
  time: number;
  message: string;
  job: number | null;
}
export interface Handoff {
  version: number;
  time: number;
  session: string;
  summary: string;
  source_revision: string | null;
  last_progress: Progress | null;
  next_action?: string;
  decisions?: string[];
  evidence?: string[];
  open_questions?: string[];
  references: { id: number; run_id: string | null }[];
}
export type ResumeReply = Reply<{
  session: string;
  progress: Progress[];
  handoff: Handoff | null;
  warnings: string[];
  jobs: JobInfo[];
  persistent: boolean;
}>;

/** The compact receipt shared between live sessions excludes log contents. */
export interface SharedReceipt {
  version: number;
  run_id: string;
  status: JobStatus;
  returncode: number | null;
  duration_ms: number | null;
  stdout_sha256: string | null;
  stderr_sha256: string | null;
  verdict: Verdict;
  capture_complete: boolean;
}
export type AuditReply = Reply<{
  audit: { time: number; action: "granted" | "read" | "revoked"; reader: string; id: number }[];
}>;
export type RouteReply = Reply<{ route: string; deadline_ms: number; durable: boolean }>;
