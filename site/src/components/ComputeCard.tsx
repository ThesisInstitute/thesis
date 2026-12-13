import type { BillCompute } from "@/data/bills";
import {
  isParameterReform,
  isPublishableCompute,
  shaped,
  withheldReason,
} from "@/lib/compute-publishability";
import { renderInline } from "@/lib/render-inline";

const chipBase =
  "inline-block rounded-full border px-2 py-0.5 [font-family:var(--font-mono)] text-[0.62rem] uppercase tracking-[0.08em]";

/**
 * One audited model run attached to the provision it prices (issue #45).
 * Shows the mechanical number with its full provenance — model version,
 * dataset build, and whether the model↔data pairing is certified. An
 * uncertified row is inadmissible for a published number (POLICYENGINE.md
 * §0.2): it still renders, never silently — provenance, a warning chip, a
 * fixed reason sentence and the reform — but every figure it carries (stats,
 * summary, note) is withheld, and no text from its certification is shown.
 * Provenance and the reform render only when they have their fixed shapes
 * (`shaped`, `isParameterReform`), so no record text reaches the card.
 */
function fmtBillions(v: number, decimals = 2): string {
  const sign = v < 0 ? "−" : "+";
  return `${sign}$${(Math.abs(v) / 1e9).toFixed(decimals)}B`;
}

function fmtPct(v: number, decimals = 1): string {
  const sign = v < 0 ? "−" : "";
  return `${sign}${(Math.abs(v) * 100).toFixed(decimals)}%`;
}

function Stat({ label, value }: { label: string; value: string }) {
  return (
    <div>
      <div className="[font-family:var(--font-mono)] text-[0.62rem] uppercase tracking-[0.1em] text-[var(--theme-text-dim)]">
        {label}
      </div>
      <div className="text-[1.05rem] font-semibold leading-[1.4] text-[var(--theme-text)]">
        {value}
      </div>
    </div>
  );
}

export function ComputeCard({ row }: { row: BillCompute }) {
  const certified = isPublishableCompute(row);
  const pairing = certified
    ? "certified pairing"
    : row.publication_hold != null ? "publication hold" : "uncertified pairing";
  // Bill JSON is cast, not validated, so any field may hold anything; a field
  // renders only in its shape, and the page never crashes on one.
  const model = shaped("model", row.model);
  const version = shaped("pe_us_version", row.pe_us_version);
  const engine = shaped("engine", row.engine);
  const dataset = shaped("dataset", row.dataset);
  const reformShown = isParameterReform(row.reform);
  const buildLabel = dataset ? (dataset.match(/build[a-z]+/i)?.[0] ?? dataset.slice(0, 24)) : null;
  const hasStats = certified && (
    (row.budgetary_impact != null && row.year != null)
    || row.ten_year_budgetary_impact != null
    || row.poverty_child_pct_change != null
    || row.beneficiaries_share != null
  );
  return (
    <div className="rounded-lg border border-[var(--theme-border)] bg-[var(--theme-bg)] p-4">
      <div className="mb-2 flex flex-wrap items-center gap-1.5">
        <span className={`${chipBase} border-[var(--theme-border)] text-[var(--theme-text-dim)]`}>
          {model ?? "unrecognized model"}
          {version ? `@${version}` : ""}
        </span>
        {buildLabel && (
          <span
            className={`${chipBase} border-[var(--theme-border)] text-[var(--theme-text-dim)]`}
            title={dataset ?? undefined}
          >
            populace {buildLabel}
          </span>
        )}
        {engine && (
          <span className={`${chipBase} border-[var(--theme-border)] text-[var(--theme-text-dim)]`}>
            {engine}
          </span>
        )}
        <span className={`${chipBase} ${certified ? "border-[#BFE3D2] bg-[#EAF7F0] text-[#1C6B4A]" : "border-[#E5C8C0] bg-[#F9EFEC] text-[#93412A]"}`}>
          {pairing}
        </span>
      </div>
      {hasStats && (
        <div className="mb-3 grid grid-cols-2 gap-3 md:grid-cols-4">
          {row.budgetary_impact != null && row.year != null && (
            <Stat label={`${row.year} federal impact`} value={fmtBillions(row.budgetary_impact)} />
          )}
          {row.ten_year_budgetary_impact != null && (
            <Stat
              label={`Ten-year federal${row.ten_year_window ? ` (${row.ten_year_window})` : ""}`}
              value={fmtBillions(row.ten_year_budgetary_impact, 1)}
            />
          )}
          {row.poverty_child_pct_change != null && (
            <Stat label="Child poverty" value={fmtPct(row.poverty_child_pct_change)} />
          )}
          {row.beneficiaries_share != null && (
            <Stat label="People gaining" value={fmtPct(row.beneficiaries_share)} />
          )}
        </div>
      )}
      {certified ? (
        <p className="m-0 mb-2 text-[0.88rem] leading-[1.6] text-[var(--theme-text-muted)]">
          {renderInline(row.result_summary)}
        </p>
      ) : (
        <div className="mb-2 text-[0.88rem] leading-[1.6] text-[var(--theme-text-muted)]">
          <p className="m-0">
            Figures withheld: this run’s numbers are inadmissible for
            publication on this bill.
          </p>
          <p className="m-0 mt-1 [font-family:var(--font-mono)] text-[0.72rem] text-[var(--theme-text-dim)]">
            {withheldReason(row)}
          </p>
        </div>
      )}
      <details className="mb-2">
        <summary className="cursor-pointer [font-family:var(--font-mono)] text-[0.68rem] uppercase tracking-[0.08em] text-[var(--theme-text-dim)]">
          Reform parameters
        </summary>
        {reformShown ? (
          <pre className="m-0 mt-2 overflow-x-auto rounded-lg border border-[var(--theme-border)] bg-[var(--theme-bg)] p-3 [font-family:var(--font-mono)] text-[0.72rem] leading-[1.5] text-[var(--theme-text)]">
            {JSON.stringify(row.reform, null, 2)}
          </pre>
        ) : (
          <p className="m-0 mt-2 [font-family:var(--font-mono)] text-[0.72rem] text-[var(--theme-text-dim)]">
            Not shown: the record&apos;s reform is not a parameter reform.
          </p>
        )}
      </details>
      {certified && row.note && (
        <p className="m-0 text-[0.78rem] leading-[1.55] text-[var(--theme-text-muted)]">
          {renderInline(row.note)}
        </p>
      )}
    </div>
  );
}

