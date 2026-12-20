/**
 * POLICYENGINE.md §0.2: a run whose certification is not certified is
 * inadmissible for a published number. ComputeCard shows a row's figures,
 * summary, reform and note only when this returns true.
 *
 * Bill JSON is cast, not validated, so every field this reads is checked at
 * runtime. Required, and withheld when missing or of another type or value:
 * - `status` "ok": the writer can certify a pairing for a run that failed;
 * - `model` "policyengine-us" and `engine` "local" or "modal": the only runs
 *   for which scripts/tools/policyengine.py gives certification_note a
 *   running model version;
 * - a `certification` object with `certified` true, a non-empty
 *   `running_model_version` equal to `certified_model_version` and to the
 *   row's `pe_us_version`, and a `build` equal to the row's non-empty
 *   `dataset`.
 * Optional, and withheld when present with any value other than null:
 * `warning`, `publication_hold`. Optional core versions are taken up in
 * `coreVersionsAgree`.
 *
 * It reads the row's own record. It does not re-verify the certification
 * against the build's release manifest.
 */
export function isPublishableCompute(row: unknown): boolean {
  if (!isRecord(row)) return false;
  if (row.publication_hold != null) return false;
  if (row.status !== "ok") return false;
  if (row.model !== "policyengine-us") return false;
  if (row.engine !== "local" && row.engine !== "modal") return false;
  const c = row.certification;
  if (!isRecord(c) || c.certified !== true || c.warning != null) return false;
  const running = c.running_model_version;
  if (!isNonEmptyString(running)) return false;
  if (c.certified_model_version !== running || row.pe_us_version !== running) return false;
  if (!isNonEmptyString(row.dataset) || c.build !== row.dataset) return false;
  return coreVersionsAgree(c.certified_core_version, c.running_core_version, row.pe_core_version);
}

/**
 * The writer on main records no core versions; a row may still carry them.
 * Each of the three must be absent, null or a string. An absent, null or empty
 * pin sets no core condition. A non-empty pin needs the block's running core
 * to equal it. In every case, the core versions the row records for its run
 * (the block's running one and the row's `pe_core_version`) agree with each
 * other and with a non-empty pin.
 */
function coreVersionsAgree(pin: unknown, running: unknown, rowCore: unknown): boolean {
  if (!isOptionalString(pin) || !isOptionalString(running) || !isOptionalString(rowCore)) return false;
  const recorded = [running, rowCore].filter((v): v is string => v != null);
  if (pin) {
    if (running !== pin) return false;
    return recorded.every((v) => v === pin);
  }
  return recorded.every((v) => v === recorded[0]);
}

export type WithheldReason = "reform_hold" | "other_hold" | "uncertified" | "record";

/** Which fixed notice a withheld row shows. Only selects among site-owned text. */
export function withheldReason(row: unknown): WithheldReason {
  if (!isRecord(row)) return "record";
  if (row.publication_hold === "reform_mismatch") return "reform_hold";
  if (row.publication_hold != null) return "other_hold";
  const c = row.certification;
  if (!isRecord(c) || c.certified !== true) return "uncertified";
  return "record";
}

export const WITHHELD_TEXT: Record<WithheldReason, string> = {
  reform_hold: "This run priced a reform other than the bill's text, so its figures are withheld.",
  other_hold: "This run is on publication hold, so its figures are withheld.",
  uncertified:
    "This run is not a certified model and data pairing (POLICYENGINE.md §0.2), so its figures are withheld.",
  record: "This run's record does not pass the publication check, so its figures are withheld.",
};

function isRecord(v: unknown): v is Record<string, unknown> {
  return typeof v === "object" && v !== null && !Array.isArray(v);
}

function isNonEmptyString(v: unknown): v is string {
  return typeof v === "string" && v.length > 0;
}

function isOptionalString(v: unknown): v is string | null | undefined {
  return v == null || typeof v === "string";
}
