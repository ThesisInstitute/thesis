import type { BillCompute } from "@/data/bills";

/**
 * POLICYENGINE.md §0.2: a run whose certification is not certified is
 * inadmissible for a published number. This is the one gate a page applies
 * before rendering any figure from a compute row (stats, summary, note).
 * Beyond the flag it requires the certification to agree with the row it
 * certifies — the measured running versions are the row's versions and equal
 * the certified ones, the reform was validated against that running model, and
 * the build is the row's dataset — so a hand-set `certified: true` over
 * mismatched provenance still withholds. Fail-closed: anything missing
 * withholds. Every provenance field it compares must be a JSON string: numbers
 * and booleans compare and format differently here and in Python (1.0 vs 1,
 * True == 1), so admitting them would let the two gates disagree. Mirrors
 * `publishable_compute_row` in scripts/tools/attach_compute.py; both are pinned
 * to tests/fixtures/compute_publishability_cases.json.
 *
 * Certification says the run is the certified model on its data build; it
 * does not say the run prices the bill. A row whose reform is not the bill's
 * text carries `publication_hold` (attach_compute.py requires it against the
 * statute registry there), and any non-null hold withholds here.
 */
export function isPublishableCompute(row: BillCompute): boolean {
  if (row.publication_hold != null) return false;
  if (!isParameterReform(row.reform)) return false;
  const c = row.certification;
  if (!c || c.certified !== true) return false;
  if (row.status !== "ok") return false;
  if (!isNonEmptyString(row.dataset) || c.build !== row.dataset) return false;
  const running = c.running_model_version;
  if (!isNonEmptyString(running) || running !== row.pe_us_version) return false;
  if (c.certified_model_version !== running) return false;
  if (c.validated_against !== `policyengine-us@${running}`) return false;
  if (row.param_source != null && row.param_source !== c.validated_against) return false;
  const certifiedCore = c.certified_core_version;
  if (certifiedCore != null) {
    if (!isNonEmptyString(certifiedCore)) return false;
    if (c.running_core_version !== certifiedCore) return false;
    if (row.pe_core_version !== certifiedCore) return false;
  } else if (c.running_core_version != null || row.pe_core_version != null) {
    // No core pin to meet, but two measurements of one run must still agree.
    if (!isNonEmptyString(c.running_core_version)) return false;
    if (row.pe_core_version !== c.running_core_version) return false;
  }
  return c.warning == null;
}

/*
 * What a card may show from a record without publishing it: values of a fixed
 * shape, never free text. No shape admits a space, "$", "%", "−" or a decimal
 * point outside a version number, so a figure as the page writes one
 * ("−$1.83B", "6.5%") cannot reach a chip; a bare integer inside an identifier
 * still can. The reform panel shows only parameter paths, date periods and the
 * number or boolean each parameter is set to, never a pasted result or prose.
 * Mirrored by
 * `_shape_ok` and `_is_parameter_reform` in scripts/tools/attach_compute.py;
 * both are pinned to `shape_grid` in tests/fixtures/compute_publishability_cases.json.
 */
const SHAPES: Record<"model" | "pe_us_version" | "engine" | "dataset", RegExp> = {
  model: /^[a-z]+(?:-[a-z]+)*$/,
  pe_us_version: /^[0-9]+\.[0-9]+\.[0-9]+$/,
  engine: /^[a-z]+(?:[-_][a-z]+)*$/,
  dataset: /^[A-Za-z0-9]+(?:[_-][A-Za-z0-9]+)*$/,
};
const PARAMETER_PATH = /^[a-z_][a-z0-9_]*(?:\.[a-z0-9_]+|\[[0-9]+\])+$/;
const PERIOD = /^[0-9]{4}-[0-9]{2}-[0-9]{2}\.[0-9]{4}-[0-9]{2}-[0-9]{2}$/;

export type ShapedField = keyof typeof SHAPES;

/** The field's value if it has its field's shape, otherwise null. */
export function shaped(field: ShapedField, value: unknown): string | null {
  return typeof value === "string" && SHAPES[field].test(value) ? value : null;
}

/**
 * A PolicyEngine parameter reform and nothing else: a non-empty object from
 * parameter paths to non-empty objects from date periods to a finite number or
 * a boolean. Anything else (a pasted run result, prose, nested figures) fails.
 */
export function isParameterReform(reform: unknown): boolean {
  if (!isPlainObject(reform)) return false;
  const params = Object.entries(reform);
  if (params.length === 0) return false;
  return params.every(([path, periods]) => {
    if (!PARAMETER_PATH.test(path) || !isPlainObject(periods)) return false;
    const values = Object.entries(periods);
    return values.length > 0 && values.every(([period, value]) =>
      PERIOD.test(period)
      && (typeof value === "boolean" || (typeof value === "number" && Number.isFinite(value))));
  });
}

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isNonEmptyString(value: unknown): value is string {
  return typeof value === "string" && value !== "";
}

/**
 * The reason line a withheld card shows: one of a fixed set of sentences,
 * chosen by comparing the record's fields, never text taken from the record.
 * A warning or version string is free text a hand edit could fill with a
 * figure, so none is interpolated; the record keeps its warning for audit.
 */
export function withheldReason(row: BillCompute): string {
  if (row.publication_hold === "reform_mismatch") {
    return "The modeled reform is not the bill's text.";
  }
  if (row.publication_hold != null) return "This run is on a publication hold.";
  if (!isParameterReform(row.reform)) return "The record's reform is not a parameter reform.";
  const c = row.certification;
  if (!c || typeof c !== "object") return "This run carries no certification.";
  if (row.status !== "ok") return "This run did not complete, so it certifies nothing.";
  if (c.certified === true) return "The certification record does not match this run's provenance.";
  const certified = c.certified_model_version;
  const running = c.running_model_version;
  if (!isNonEmptyString(certified)) {
    return "The data build's release manifest certifies no model version.";
  }
  if (running !== certified) {
    return "The model version that ran is not the one the data build certifies.";
  }
  const certifiedCore = c.certified_core_version;
  if (isNonEmptyString(certifiedCore) && c.running_core_version !== certifiedCore) {
    return "The core version that ran is not the one the data build certifies.";
  }
  if (c.validated_against !== `policyengine-us@${running}`) {
    return "The reform was not validated against the model that ran.";
  }
  return "This run is not certified for its data build.";
}
