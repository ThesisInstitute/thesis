import { render } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import fixture from "../../../tests/fixtures/compute_publishability_cases.json";
import { ComputeCard } from "@/components/ComputeCard";
import { type BillCompute, loadBills } from "@/data/bills";
import {
  isParameterReform,
  isPublishableCompute,
  shaped,
  type ShapedField,
  withheldReason,
} from "@/lib/compute-publishability";

/**
 * POLICYENGINE.md §0.2: a run whose certification is not certified is
 * inadmissible for a published number. Motivated by S.3596 (2026-07-31 to
 * 2026-10-22): the bill page showed −$1.83B / −$17.1B under an "uncertified
 * pairing" chip as "claimed-tier evidence", which the contract forbids.
 * The fixture is shared with tests/test_compute_publication_gate.py so the
 * site gate and attach_compute's Python gate cannot drift apart.
 */
const cases = fixture.cases as unknown as {
  name: string;
  publishable: boolean;
  row: BillCompute;
}[];

const grid = fixture.type_grid as unknown as {
  row_fields: string[];
  certification_fields: string[];
  values: unknown[];
};

const holds = fixture.hold_grid.withholding as unknown[];

const shapes = fixture.shape_grid as unknown as Record<ShapedField | "reform", { ok: unknown[]; bad: unknown[] }>;

const FIGURE_TEXT = ["−$1.83B", "−$17.1B", "Child poverty", "People gaining", "FIGURE-SUMMARY", "FIGURE-NOTE"];

describe("compute publication gate", () => {
  it("covers both verdicts", () => {
    expect(new Set(cases.map((c) => c.publishable))).toEqual(new Set([true, false]));
  });

  for (const c of cases) {
    it(`${c.publishable ? "publishes" : "withholds"}: ${c.name}`, () => {
      expect(isPublishableCompute(c.row)).toBe(c.publishable);
      const { container, unmount } = render(<ComputeCard row={c.row} />);
      const text = container.textContent ?? "";
      if (c.publishable) {
        for (const figure of FIGURE_TEXT) expect(text).toContain(figure);
        expect(text).toContain("certified pairing");
        expect(text).not.toContain("uncertified pairing");
        expect(text).not.toContain("Figures withheld");
      } else {
        // No figure of any kind: stats, summary and note are all withheld,
        // and on these fixture rows nothing else on the card carries a dollar
        // amount (provenance strings display as recorded, so this holds for
        // the fixture, not for arbitrary metadata).
        for (const figure of FIGURE_TEXT) expect(text).not.toContain(figure);
        expect(text).not.toContain("$");
        expect(text).toContain(c.row.publication_hold != null ? "publication hold" : "uncertified pairing");
        expect(text).not.toContain(c.row.publication_hold != null ? "uncertified pairing" : "publication hold");
        expect(text).toContain("Figures withheld");
        // Provenance still shows: the run is listed, never silently dropped.
        expect(text).toContain("Reform parameters");
        expect(text).toContain("policyengine-us");
      }
      unmount();
    });
  }

  // Hunt r3, finding 1: a warning is free text, so the reason line never shows it.
  const REASONS = new Set([
    "This run carries no certification.",
    "This run did not complete, so it certifies nothing.",
    "The certification record does not match this run's provenance.",
    "The data build's release manifest certifies no model version.",
    "The model version that ran is not the one the data build certifies.",
    "The core version that ran is not the one the data build certifies.",
    "The reform was not validated against the model that ran.",
    "This run is not certified for its data build.",
    "The modeled reform is not the bill's text.",
    "This run is on a publication hold.",
    "The record's reform is not a parameter reform.",
  ]);

  it("gives a withheld card one of the fixed reasons, never the record's text", () => {
    const withheld = [...cases.filter((c) => !c.publishable).map((c) => c.row)];
    for (const hold of holds) {
      const row = structuredClone(cases[0].row) as unknown as Record<string, unknown>;
      row.publication_hold = structuredClone(hold);
      withheld.push(row as unknown as BillCompute);
    }
    for (const value of grid.values) {
      for (const field of grid.certification_fields) {
        const row = structuredClone(cases[0].row);
        (row.certification as unknown as Record<string, unknown>)[field] = structuredClone(value);
        withheld.push(row);
      }
    }
    for (const row of withheld) {
      const reason = withheldReason(row);
      expect(REASONS.has(reason), reason).toBe(true);
      const warning = row.certification?.warning;
      if (typeof warning === "string" && warning !== "") expect(reason).not.toContain(warning);
    }
  });

  it("never shows a warning's figures", () => {
    for (const warning of ["was −$1.83B", "Child poverty −1.2%; people gaining 6.5%"]) {
      const row = structuredClone(cases[0].row);
      row.certification = { ...row.certification!, certified: false, warning };
      const { container, unmount } = render(<ComputeCard row={row} />);
      const html = container.innerHTML;
      for (const figure of ["$", "1.83", "1.2%", "6.5%"]) expect(html).not.toContain(figure);
      unmount();
    }
  });

  it("shows no record text on a withheld card, whatever field carries it", () => {
    // r5 review (GG2, TC1): the reform panel rendered whatever `reform` held.
    // Every string anywhere in the row, the reform included and with no field
    // skipped, carries a sentinel written the way the page writes a figure.
    // None may reach a withheld card (POLICYENGINE.md §0.2).
    const row = structuredClone(cases[0].row) as unknown as Record<string, unknown>;
    (row.certification as Record<string, unknown>).warning = "a warning";
    row.reform = { "gov.irs.credits.ctc.refundable.phase_in.threshold": { "2026-01-01.2100-12-31": "x" } };
    const sentinels = new Map<string, string>();
    const mark = (obj: Record<string, unknown>, prefix: string) => {
      for (const [key, value] of Object.entries(obj)) {
        const path = prefix ? `${prefix}.${key}` : key;
        if (typeof value === "string") {
          const sentinel = `SENTINEL${sentinels.size} −$9.99B`;
          sentinels.set(path, sentinel);
          obj[key] = sentinel;
        } else if (value && typeof value === "object" && !Array.isArray(value)) {
          mark(value as Record<string, unknown>, path);
        }
      }
    };
    mark(row, "");
    (row.certification as Record<string, unknown>).certified = false;
    const compute = row as unknown as BillCompute;
    expect(isPublishableCompute(compute)).toBe(false);
    const { container } = render(<ComputeCard row={compute} />);
    const html = container.innerHTML;
    const shown = [...sentinels].filter(([, s]) => html.includes(s.split(" ")[0])).map(([path]) => path);
    expect(shown).toEqual([]);
    expect(html).not.toContain("9.99");
    for (const path of ["model", "dataset", "engine", "pe_us_version", "result_summary", "note",
      "certification.warning", "reform.gov.irs.credits.ctc.refundable.phase_in.threshold.2026-01-01.2100-12-31"]) {
      expect(sentinels.has(path), path).toBe(true);
    }
  });

  it("still lists well-formed provenance and the reform on a withheld card", () => {
    const row = structuredClone(cases[0].row);
    row.certification = { ...row.certification!, certified: false };
    const { container } = render(<ComputeCard row={row} />);
    const text = container.textContent ?? "";
    for (const shown of ["policyengine-us@1.764.6", "populace buildp", "modal", "phase_in.threshold",
      "2026-01-01.2100-12-31"]) expect(text).toContain(shown);
    expect(text).not.toContain("unrecognized model");
  });

  it("never renders a reform that is not a parameter reform (r5 review GG2, TC1)", () => {
    const archived = structuredClone(cases[0].row) as unknown as Record<string, unknown>;
    for (const reform of [archived, { budgetary_impact: -1826050568.8 }, { "gov.x.y": { "2026-01-01.2100-12-31": "−$1.83B" } }]) {
      for (const hold of [null, "reform_mismatch"]) {
        const row = structuredClone(cases[0].row);
        row.reform = structuredClone(reform) as BillCompute["reform"];
        row.publication_hold = hold as BillCompute["publication_hold"];
        row.certification = { ...row.certification!, certified: false };
        expect(isPublishableCompute(row)).toBe(false);
        expect(withheldReason(row)).toBe(hold == null
          ? "The record's reform is not a parameter reform."
          : "The modeled reform is not the bill's text.");
        const { container, unmount } = render(<ComputeCard row={row} />);
        const text = container.textContent ?? "";
        for (const figure of ["1826050568", "1.83", "$", "FIGURE-SUMMARY", "Child poverty"]) expect(text).not.toContain(figure);
        expect(text).toContain("Not shown: the record's reform is not a parameter reform.");
        unmount();
      }
    }
  });

  // The Python side walks the same grid (tests/test_compute_publication_gate.py).
  it("shows a field only in its shape, as the shape grid and attach_compute.py agree", () => {
    for (const field of ["model", "pe_us_version", "engine", "dataset"] as ShapedField[]) {
      for (const value of shapes[field].ok) expect(shaped(field, value), `${field} ${value}`).toBe(value);
      for (const value of shapes[field].bad) expect(shaped(field, value), `${field} ${JSON.stringify(value)}`).toBeNull();
    }
    for (const reform of shapes.reform.ok) expect(isParameterReform(reform), JSON.stringify(reform)).toBe(true);
    for (const reform of shapes.reform.bad) expect(isParameterReform(reform), JSON.stringify(reform)).toBe(false);
    for (const value of [NaN, Infinity, -Infinity]) {
      expect(isParameterReform({ "gov.x.y": { "2026-01-01.2100-12-31": value } })).toBe(false);
    }
    expect(shapes.reform.ok.length * shapes.reform.bad.length).toBeGreaterThan(0);
  });

  // The Python gate walks the same grid (tests/test_compute_publication_gate.py).
  it("withholds when any provenance field is not a string", () => {
    expect(isPublishableCompute(cases[0].row)).toBe(true);
    let checked = 0;
    for (const value of grid.values) {
      for (const field of grid.row_fields) {
        const row = structuredClone(cases[0].row) as unknown as Record<string, unknown>;
        row[field] = structuredClone(value);
        expect(isPublishableCompute(row as unknown as BillCompute), `${field}=${JSON.stringify(value)}`).toBe(false);
        checked++;
      }
      for (const field of grid.certification_fields) {
        const row = structuredClone(cases[0].row);
        (row.certification as unknown as Record<string, unknown>)[field] = structuredClone(value);
        expect(isPublishableCompute(row), `certification.${field}=${JSON.stringify(value)}`).toBe(false);
        checked++;
      }
    }
    expect(checked).toBe(grid.values.length * (grid.row_fields.length + grid.certification_fields.length));
  });

  // The Python gate walks the same values (tests/test_compute_publication_gate.py).
  it("withholds on any non-null hold, whatever its type", () => {
    for (const hold of holds) {
      const row = structuredClone(cases[0].row) as unknown as Record<string, unknown>;
      row.publication_hold = structuredClone(hold);
      expect(isPublishableCompute(row as unknown as BillCompute), JSON.stringify(hold)).toBe(false);
    }
    const row = structuredClone(cases[0].row);
    row.publication_hold = null;
    expect(isPublishableCompute(row)).toBe(true);
  });

  // Codex cloud review 2026-11-30, P2: a certified row with no single-year
  // figure lost its whole stats grid, ten-year figure included.
  it("shows every certified stat the row has, with or without a single-year figure", () => {
    const row = structuredClone(cases[0].row);
    delete row.budgetary_impact;
    const { container, unmount } = render(<ComputeCard row={row} />);
    const text = container.textContent ?? "";
    for (const figure of ["−$17.1B", "Child poverty", "People gaining"]) expect(text).toContain(figure);
    expect(text).not.toContain("−$1.83B");
    unmount();
    const noYear = structuredClone(cases[0].row);
    delete noYear.year;
    const second = render(<ComputeCard row={noYear} />);
    expect(second.container.textContent).toContain("−$17.1B");
    expect(second.container.textContent).not.toContain("−$1.83B");
    second.unmount();
  });
});

describe("published bill compute rows", () => {
  const rows = loadBills().flatMap((bill) =>
    bill.provisions.flatMap((p, i) =>
      (p.compute ?? []).map((row) => ({ slug: bill.slug, provision: i, row })),
    ),
  );

  it("never claim a certification their provenance contradicts", () => {
    for (const { row } of rows) {
      if (row.certification?.certified === true) {
        // A hold withholds a certified row; the certification itself must still agree.
        expect(isPublishableCompute({ ...row, publication_hold: null })).toBe(true);
      }
    }
  });

  // S.3596 §2 sets a $1 threshold; both archived runs priced $0, a proxy.
  it("S.3596 withholds its proxy figures: certified at exact runtime, held for the bill's text", () => {
    const s3596 = rows.filter((r) => r.slug === "s3596-119");
    expect(s3596).toHaveLength(1);
    const { row } = s3596[0];
    expect(row.publication_hold).toBe("reform_mismatch");
    expect(isPublishableCompute(row)).toBe(false);
    expect(withheldReason(row)).toBe("The modeled reform is not the bill's text.");
    expect(row.certification?.validated_against).toBe(`policyengine-us@${row.pe_us_version}`);
    expect(JSON.stringify(row)).not.toContain("claimed-tier");
    const { container, unmount } = render(<ComputeCard row={row} />);
    const text = container.textContent ?? "";
    for (const figure of ["−$1.83B", "−$17.1B", "Child poverty", "People gaining", "decile"]) {
      expect(text).not.toContain(figure);
    }
    expect(text).toContain("publication hold");
    unmount();
  });
});
