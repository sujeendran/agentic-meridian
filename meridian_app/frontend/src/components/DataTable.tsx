/** Data table (per the "sortable-table" guide): a real <table> with a caption, sortable columns as
 *  buttons inside <th> with aria-sort on the sorted header only, one status message per sort, numbers
 *  compared as numbers, a sticky header, and a keyboard-scrollable region for wide tables. */
import { useId, useMemo, useState, type ReactNode } from "react";

export interface Column<R> {
  key: string;
  /** Header text; also used in the sort announcement. */
  header: string;
  cell: (row: R) => ReactNode;
  /** Makes the column sortable. Return raw values (numbers, ISO dates), not formatted text. */
  sortValue?: (row: R) => number | string | null | undefined;
  /** Right-aligned tabular figures. */
  numeric?: boolean;
  /** Clip long content to one line; the returned text becomes the tooltip. */
  truncate?: (row: R) => string;
  width?: string;
}

export type SortState = { key: string; dir: "ascending" | "descending" };

const collator = new Intl.Collator(undefined, { numeric: true, sensitivity: "base" });

export function DataTable<R>({ caption, captionHidden = false, columns, rows, rowKey, selectedKey, initialSort, empty, maxHeight, testid, rowTestid, rowClassName }: {
  caption: ReactNode;
  /** Keep the caption for screen readers but don't show it (when a card title already says it). */
  captionHidden?: boolean;
  columns: Column<R>[];
  rows: R[];
  rowKey: (row: R) => string;
  selectedKey?: string | null;
  initialSort?: SortState;
  empty?: ReactNode;
  /** Scroll vertically past this height, with the header pinned. */
  maxHeight?: string;
  testid?: string;
  rowTestid?: (row: R) => string;
  /** Extra row class, e.g. "dim" for rejected items. */
  rowClassName?: (row: R) => string | undefined;
}) {
  const [sort, setSort] = useState<SortState | null>(initialSort ?? null);
  const [message, setMessage] = useState("");
  const captionId = useId();

  const sorted = useMemo(() => {
    const col = sort && columns.find((c) => c.key === sort.key);
    if (!sort || !col?.sortValue) return rows;
    const value = col.sortValue;
    const factor = sort.dir === "ascending" ? 1 : -1;
    // read each value once; empty values always sort last
    return rows
      .map((row) => ({ row, v: value(row) }))
      .sort((a, b) => {
        const an = a.v == null || a.v === "" || (typeof a.v === "number" && Number.isNaN(a.v));
        const bn = b.v == null || b.v === "" || (typeof b.v === "number" && Number.isNaN(b.v));
        if (an || bn) return an === bn ? 0 : an ? 1 : -1;
        const d = typeof a.v === "number" && typeof b.v === "number" ? a.v - b.v : collator.compare(String(a.v), String(b.v));
        return factor * d;
      })
      .map((x) => x.row);
  }, [rows, sort, columns]);

  const sortBy = (c: Column<R>) => {
    const dir = sort?.key === c.key && sort.dir === "ascending" ? "descending" : "ascending";
    setSort({ key: c.key, dir });
    setMessage(`Sorted by ${c.header}, ${dir}, ${rows.length} rows`);
  };

  return (
    <div className="ui-table-wrap" role="region" aria-labelledby={captionId} tabIndex={0}
         style={maxHeight ? { maxHeight } : undefined} data-testid={testid}>
      <table className="ui-table">
        <caption id={captionId} className={captionHidden ? "ui-visually-hidden" : undefined}>{caption}</caption>
        <thead>
          <tr>
            {columns.map((c) => (
              <th key={c.key} scope="col" aria-sort={sort?.key === c.key ? sort.dir : undefined}
                  data-numeric={c.numeric ? "" : undefined} style={c.width ? { width: c.width } : undefined}>
                {c.sortValue ? (
                  <button type="button" aria-description="Sortable" onClick={() => sortBy(c)}>
                    {c.header}
                    <span className="ui-sort" aria-hidden="true" />
                  </button>
                ) : c.header}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {sorted.length ? sorted.map((r) => {
            const k = rowKey(r);
            return (
              <tr key={k} data-selected={selectedKey === k ? "" : undefined} data-testid={rowTestid?.(r)} className={rowClassName?.(r)}>
                {columns.map((c) => (
                  <td key={c.key} data-numeric={c.numeric ? "" : undefined}>
                    {c.truncate ? <span className="ui-truncate" title={c.truncate(r)}>{c.cell(r)}</span> : c.cell(r)}
                  </td>
                ))}
              </tr>
            );
          }) : (
            <tr><td colSpan={columns.length} className="ui-table-empty">{empty ?? "Nothing here yet."}</td></tr>
          )}
        </tbody>
      </table>
      {/* one message per sort; never aria-live on the table itself */}
      <span role="status" className="ui-visually-hidden">{message}</span>
    </div>
  );
}

/** A sortable header for hand-built tables (`table.grid`): the same button-in-<th> pattern as
 *  DataTable, with aria-sort only on the sorted column. */
export function SortHeader({ label, sort, onSort, numeric, title }: {
  label: ReactNode; sort?: "ascending" | "descending"; onSort: () => void; numeric?: boolean; title?: string;
}) {
  return (
    <th scope="col" aria-sort={sort} className={numeric ? "num" : undefined} title={title}>
      <button type="button" className="th-sort" aria-description="Sortable" onClick={onSort}>
        {label}<span className="ui-sort" aria-hidden="true" />
      </button>
    </th>
  );
}
