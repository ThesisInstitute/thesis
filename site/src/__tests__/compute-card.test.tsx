import { render } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { ComputeCard } from "@/components/ComputeCard";
import type { BillCompute } from "@/data/bills";
import {
  isPublishableCompute,
  WITHHELD_TEXT,
  withheldReason,
  type WithheldReason,
} from "@/lib/compute-publishability";

/**
 * POLICYENGINE.md §0.2: a run whose certification is not certified is
 * inadmissible for a published number. Until 2026-12-13 (#499) the S.3596
 * bill page showed this row's −$1.83B and −$17.1B under an "uncertified
 * pairing" chip, with a note calling them "claimed-tier evidence".
 */
const S3596_ROW: Record<string, unknown> = {
    "model": "policyengine-us",
    "reform": {
      "gov.irs.credits.ctc.refundable.phase_in.threshold": {
        "2026-01-01.2100-12-31": 0
      }
    },
    "result_summary": "Gains concentrate in the lowest income deciles (decile 1 averages +$32/yr vs +$0.30 for decile 10); Gini falls 0.02%. The annual cost declines from $1.86B to $1.53B across the window as earnings growth lifts families past the old $2,500 floor. State income-tax revenue falls about $0.35M per year — itemized separately and excluded from the federal figures above.",
    "engine": "modal",
    "pe_us_version": "1.764.6",
    "pe_core_version": "3.26.11",
    "dataset": "populace-us-2024-buildp-sparse-rmloss100-cae8640-20260728T011454Z",
    "certification": {
      "certified_model_version": "1.764.6",
      "running_model_version": "1.764.6",
      "certified": false
    },
    "year": 2026,
    "region": "us",
    "status": "ok",
    "budgetary_impact": -1826050568.8,
    "ten_year_budgetary_impact": -17069142980.93,
    "ten_year_window": "2026-2035",
    "poverty_child_pct_change": -0.0115527,
    "beneficiaries_share": 0.0648,
    "note": "Certification pending (prb4 re-review, 2026-07-31): the committed evidence validates against policyengine-us@1.784.3 while the Modal artifact records pe_us_version 1.764.6, and the validation path has fail-open branches — 'certified' is not yet proven at exact runtime. Figure retained as claimed-tier evidence with this caveat. Static microsim, one evidence stream with its own error bars. Anchors: PolicyEngine -$1.6B/yr on an older data build; Tax Policy Center ~$1.0B/yr.",
    "source": "Audited call path scripts/tools/policyengine.py per POLICYENGINE.md; run scripts/tools/modal_economy.py 2026-07-31 on the certified stack; full artifacts bills/stronger-start-working-families-act/buildP-economy-2026.json and buildP-sweep-2026-2035.json (sum-checked; PR #64)."
  };

type Row = Record<string, unknown>;

const BUILD = "populace-us-2024-buildp-sparse-rmloss100-cae8640-20260728T011454Z";
const THRESHOLD = "gov.irs.credits.ctc.refundable.phase_in.threshold";

// The same row with a certification block as certification_note writes a
// certified one (scripts/tools/policyengine.py). It keeps the row's
// pe_core_version, which that writer does not emit.
const CERTIFIED: Row = {
  ...S3596_ROW,
  note: "Certified run.",
  certification: {
    build: BUILD,
    certified_model_version: "1.764.6",
    running_model_version: "1.764.6",
    certified: true,
    warning: null,
  },
};

// The bare row behind each fixed notice. A withheld card must render exactly
// as its reason's bare row does.
const BARE: Record<WithheldReason, unknown> = {
  reform_hold: { publication_hold: "reform_mismatch" },
  other_hold: { publication_hold: "x" },
  uncertified: {},
  record: { certification: { certified: true } },
};

const html = (row: unknown) => render(<ComputeCard row={row as BillCompute} />).container.innerHTML;
const text = (row: unknown) => render(<ComputeCard row={row as BillCompute} />).container.textContent ?? "";

function withCert(patch: Row): Row {
  return { ...CERTIFIED, certification: { ...(CERTIFIED.certification as Row), ...patch } };
}

function without(row: Row, key: string): Row {
  const copy = { ...row };
  delete copy[key];
  return copy;
}

const ABSENT = Symbol("absent");
type Core = string | null | unknown | typeof ABSENT;

/** CERTIFIED with the core pin, the block's running core and the row's core set; ABSENT drops the key. */
function core(pin: Core, running: Core, rowCore: Core): Row {
  const cert: Row = { ...(CERTIFIED.certification as Row) };
  const row: Row = without(CERTIFIED, "pe_core_version");
  if (pin !== ABSENT) cert.certified_core_version = pin;
  if (running !== ABSENT) cert.running_core_version = running;
  if (rowCore !== ABSENT) row.pe_core_version = rowCore;
  return { ...row, certification: cert };
}

describe("the S.3596 row the page showed", () => {
  it("is withheld, and renders exactly the bare uncertified notice", () => {
    expect(isPublishableCompute(S3596_ROW)).toBe(false);
    expect(withheldReason(S3596_ROW)).toBe("uncertified");
    expect(html(S3596_ROW)).toBe(html(BARE.uncertified));
    const shown = text(S3596_ROW);
    expect(shown).toContain("figures withheld");
    expect(shown).toContain(WITHHELD_TEXT.uncertified);
    for (const leak of ["1.83", "17.1", "1.86", "1.53", "claimed-tier", "uncertified pairing", "1.764.6", "buildp", "modal", "gov.irs", "$"]) {
      expect(shown).not.toContain(leak);
    }
  });

  it("shows its figures once certified, so the gate does not hide good rows", () => {
    expect(isPublishableCompute(CERTIFIED)).toBe(true);
    const shown = text(CERTIFIED);
    for (const want of ["−$1.83B", "−$17.1B", "certified pairing", "policyengine-us@1.764.6"]) {
      expect(shown).toContain(want);
    }
  });
});

describe("isPublishableCompute", () => {
  // Each withheld row must render exactly as the bare row for its reason.
  const withheld: [string, unknown, WithheldReason][] = [
    ["certified false", withCert({ certified: false }), "uncertified"],
    ["certified as a string", withCert({ certified: "true" }), "uncertified"],
    ["certified as a number", withCert({ certified: 1 }), "uncertified"],
    ["no certification", without(CERTIFIED, "certification"), "uncertified"],
    ["null certification", { ...CERTIFIED, certification: null }, "uncertified"],
    ["certification as an array", { ...CERTIFIED, certification: [CERTIFIED.certification] }, "uncertified"],
    ["certification as a string", { ...CERTIFIED, certification: "certified" }, "uncertified"],
    ["a warning", withCert({ warning: "UNCERTIFIED PAIRING" }), "record"],
    ["status pending", { ...CERTIFIED, status: "pending" }, "record"],
    ["another model", { ...CERTIFIED, model: "policyengine-uk" }, "record"],
    ["the hosted API engine", { ...CERTIFIED, engine: "api" }, "record"],
    ["running model differs from certified", withCert({ running_model_version: "1.784.3" }), "record"],
    ["certified model differs from running", withCert({ certified_model_version: "1.784.3" }), "record"],
    ["row version differs", { ...CERTIFIED, pe_us_version: "1.784.3" }, "record"],
    ["build differs from dataset", withCert({ build: "populace-us-2024-buildq" }), "record"],
    ["reform hold", { ...CERTIFIED, publication_hold: "reform_mismatch" }, "reform_hold"],
    ["unknown hold", { ...CERTIFIED, publication_hold: "anything" }, "other_hold"],
    ["empty hold", { ...CERTIFIED, publication_hold: "" }, "other_hold"],
    ["hold false", { ...CERTIFIED, publication_hold: false }, "other_hold"],
    ["null row", null, "record"],
    ["empty array row", [], "record"],
    ["array row", [CERTIFIED], "record"],
    ["string row", "row", "record"],
    ["number row", 5, "record"],
  ];
  it.each(withheld)("withholds a row with %s", (_name, row, reason) => {
    expect(isPublishableCompute(row)).toBe(false);
    expect(withheldReason(row)).toBe(reason);
    expect(html(row)).toBe(html(BARE[reason]));
  });

  const published: [string, Row][] = [
    ["the certified row", CERTIFIED],
    ["a null hold", { ...CERTIFIED, publication_hold: null }],
    ["no warning field", { ...CERTIFIED, certification: without(CERTIFIED.certification as Row, "warning") }],
    ["the local engine", { ...CERTIFIED, engine: "local" }],
  ];
  it.each(published)("publishes %s", (_name, row) => {
    expect(isPublishableCompute(row)).toBe(true);
    expect(text(row)).toContain("−$1.83B");
  });
});

/*
 * Each field the check reads, the certification block included, set to the 13
 * values in ODD. A value publishes only where its field allows it. Any other
 * withholds, gives the reason this table expects for that field, and renders
 * exactly as the bare row for that reason.
 */
describe("field types", () => {
  const P = "3.26.11";
  const ODD: unknown[] = [ABSENT, null, "", 7, 0, -1, 1.5, false, true, [], [P], {}, { v: P }];
  const label = (v: unknown) => (v === ABSENT ? "absent" : JSON.stringify(v));
  const set = (row: Row, key: string, v: unknown): Row => (v === ABSENT ? without(row, key) : { ...row, [key]: v });
  const setCert = (v: unknown, ...keys: string[]): Row => {
    let cert = CERTIFIED.certification as Row;
    for (const key of keys) cert = set(cert, key, v);
    return { ...CERTIFIED, certification: cert };
  };
  const nullish = (v: unknown) => v === ABSENT || v === null;
  const noPin = (v: unknown) => nullish(v) || v === "";
  const never = () => false;
  // [field, set it to v, does v publish, the reason a withheld value gives]
  const fields: [string, (v: unknown) => Row, (v: unknown) => boolean, WithheldReason][] = [
    ["status", (v) => set(CERTIFIED, "status", v), never, "record"],
    ["model", (v) => set(CERTIFIED, "model", v), never, "record"],
    ["engine", (v) => set(CERTIFIED, "engine", v), never, "record"],
    ["certification block", (v) => set(CERTIFIED, "certification", v), never, "uncertified"],
    ["certified", (v) => setCert(v, "certified"), (v) => v === true, "uncertified"],
    ["warning", (v) => setCert(v, "warning"), nullish, "record"],
    ["running model", (v) => setCert(v, "running_model_version"), never, "record"],
    ["certified model", (v) => setCert(v, "certified_model_version"), never, "record"],
    ["row model", (v) => set(CERTIFIED, "pe_us_version", v), never, "record"],
    ["all three model versions", (v) => set(setCert(v, "running_model_version", "certified_model_version"), "pe_us_version", v), never, "record"],
    ["dataset", (v) => set(CERTIFIED, "dataset", v), never, "record"],
    ["build", (v) => setCert(v, "build"), never, "record"],
    ["dataset and build", (v) => set(setCert(v, "build"), "dataset", v), never, "record"],
    ["publication_hold", (v) => set(CERTIFIED, "publication_hold", v), nullish, "other_hold"],
    ["core pin alone", (v) => core(v, ABSENT, ABSENT), noPin, "record"],
    ["running core alone", (v) => core(ABSENT, v, ABSENT), noPin, "record"],
    ["row core alone", (v) => core(ABSENT, ABSENT, v), noPin, "record"],
  ];
  const cases = fields.flatMap(([name, make, allowed, reason]) =>
    ODD.map((v) => [`${name} ${label(v)}`, make(v), allowed(v), reason] as [string, Row, boolean, WithheldReason]),
  );
  it.each(cases)("%s", (_name, row, publishes, reason) => {
    expect(isPublishableCompute(row)).toBe(publishes);
    if (publishes) {
      expect(text(row)).toContain("−$1.83B");
    } else {
      expect(withheldReason(row)).toBe(reason);
      expect(html(row)).toBe(html(BARE[reason]));
    }
  });
});

/*
 * Core versions: the certification's pin, its running core and the row's
 * pe_core_version. Each [pin, running, row core]; ABSENT drops the key.
 */
describe("core versions", () => {
  const P = "3.26.11";
  const published: [string, Core, Core, Core][] = [
    ["none recorded", ABSENT, ABSENT, ABSENT],
    ["only the row's", ABSENT, ABSENT, P],
    ["pin, running and row agree", P, P, P],
    ["pin and running agree, no row core", P, P, ABSENT],
    ["pin and running agree, null row core", P, P, null],
    ["null pin, running and row agree", null, "3.26.99", "3.26.99"],
    ["no pin, empty running core only", null, "", ABSENT],
    ["empty pin, all empty", "", "", ""],
    ["empty pin, any running core only", "", "3.26.99", ABSENT],
  ];
  it.each(published)("publishes with %s", (_name, pin, running, rowCore) => {
    expect(isPublishableCompute(core(pin, running, rowCore))).toBe(true);
  });

  const withheld: [string, Core, Core, Core][] = [
    ["a row core that conflicts with the pin", P, P, "3.26.12"],
    ["a running core that conflicts with the pin", P, "3.26.12", "3.26.12"],
    ["a running core that conflicts with the pin and row", P, "3.26.12", P],
    ["a pin and no running core", P, ABSENT, P],
    ["a pin and nothing else", P, ABSENT, ABSENT],
    ["a pin and a null running core", P, null, P],
    ["no pin, conflicting recorded cores", null, P, "3.26.12"],
    ["no pin, empty running core and a row core", ABSENT, "", P],
    ["a pin as an array", [P], "3.26.12", ABSENT],
    ["a pin as an object", { version: P }, "3.26.12", ABSENT],
    ["a pin as a number", 3.2611, "3.26.12", ABSENT],
    ["a pin as a boolean", true, "3.26.12", ABSENT],
    ["a pin of false", false, "3.26.12", ABSENT],
    ["a pin of zero", 0, "3.26.12", ABSENT],
    ["a running core as a number", ABSENT, 3.2611, ABSENT],
    ["a running core as an array", P, [P], ABSENT],
    ["a row core as a number", ABSENT, ABSENT, 3.2611],
    ["a row core as a boolean", P, P, true],
  ];
  it.each(withheld)("withholds with %s", (_name, pin, running, rowCore) => {
    const row = core(pin, running, rowCore);
    expect(isPublishableCompute(row)).toBe(false);
    expect(html(row)).toBe(html(BARE.record));
  });
});

/*
 * A withheld card shows only text the site owns. The sentinel row keeps the
 * row schema's keys and adds one sentinel key to the row and one to its
 * certification. Every string and number value is a sentinel, except the
 * check's own literals (status, model, engine, certified, the hold value);
 * the version and dataset sentinels repeat where the check needs fields to be
 * equal. One variant replaces every key with a sentinel as well. The
 * realistic variants keep real parameter names and dates and put a result
 * where a parameter value goes. Each withheld card must render exactly as a
 * bare row with the same reason does.
 */
describe("a withheld card renders nothing from the row", () => {
  let n = 0;
  const tag = () => `Zq${++n}Zq`;
  const num = () => 7_000_000_000 + ++n * 1_234_567.891;
  const sentinelTree = (v: unknown): unknown => {
    if (typeof v === "string") return tag();
    if (typeof v === "number") return num();
    if (Array.isArray(v)) return v.map(sentinelTree);
    if (v && typeof v === "object") {
      return Object.fromEntries(Object.entries(v).map(([, x]) => [tag(), sentinelTree(x)]));
    }
    return v;
  };
  const version = tag();
  const dataset = tag();
  const SENTINEL: Row = {
    model: "policyengine-us",
    engine: "modal",
    dataset,
    pe_us_version: version,
    pe_core_version: tag(),
    reform: sentinelTree(S3596_ROW.reform),
    year: num(),
    region: tag(),
    status: "ok",
    budgetary_impact: num(),
    ten_year_budgetary_impact: num(),
    ten_year_window: tag(),
    poverty_child_pct_change: num(),
    beneficiaries_share: num(),
    result_summary: tag(),
    note: tag(),
    source: tag(),
    [tag()]: tag(),
    certification: {
      build: dataset,
      certified_model_version: version,
      running_model_version: version,
      certified: true,
      warning: null,
      [tag()]: tag(),
    },
  };
  const sentinelCert = SENTINEL.certification as Row;
  const disguised = { [THRESHOLD]: { "2026-01-01.2100-12-31": -1826050568.8 } };

  it("would show sentinels if the gate let the row through", () => {
    expect(isPublishableCompute(SENTINEL)).toBe(true);
    expect(html(SENTINEL)).toMatch(/Zq\d+Zq/);
  });

  const pinned = tag();
  const variants: [string, unknown][] = [
    ["every key replaced", sentinelTree(SENTINEL)],
    ["reform hold", { ...SENTINEL, publication_hold: "reform_mismatch" }],
    ["sentinel hold", { ...SENTINEL, publication_hold: tag() }],
    ["not certified", { ...SENTINEL, certification: { ...sentinelCert, certified: false } }],
    ["a warning", { ...SENTINEL, certification: { ...sentinelCert, warning: tag() } }],
    ["unfinished", { ...SENTINEL, status: tag() }],
    ["another model", { ...SENTINEL, model: tag() }],
    ["another engine", { ...SENTINEL, engine: tag() }],
    ["version mismatch", { ...SENTINEL, pe_us_version: tag() }],
    ["core mismatch", { ...SENTINEL, certification: { ...sentinelCert, certified_core_version: tag(), running_core_version: tag() } }],
    ["row core against the pin", { ...SENTINEL, certification: { ...sentinelCert, certified_core_version: pinned, running_core_version: pinned } }],
    ["the S.3596 row", S3596_ROW],
    ["the S.3596 row with its result as the parameter", { ...S3596_ROW, reform: disguised }],
    ["a certified row on reform hold with its result as the parameter", { ...CERTIFIED, publication_hold: "reform_mismatch", reform: disguised }],
    ["a certified row with a warning", withCert({ warning: "UNCERTIFIED PAIRING" })],
  ];
  it.each(variants)("with %s", (_name, row) => {
    expect(isPublishableCompute(row)).toBe(false);
    const out = html(row);
    expect(out).not.toMatch(/Zq\d+Zq/);
    expect(out).not.toContain("$");
    expect(out).not.toContain("gov.");
    expect(out).toBe(html(BARE[withheldReason(row)]));
  });

  it("gives each reason its own fixed text", () => {
    for (const reason of Object.keys(BARE) as WithheldReason[]) {
      expect(withheldReason(BARE[reason])).toBe(reason);
      expect(text(BARE[reason])).toContain(WITHHELD_TEXT[reason]);
    }
  });
});
