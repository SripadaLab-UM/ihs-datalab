import { useQuery } from "@tanstack/react-query";

import { api, type Health } from "@/api/client";

import { Section } from "./Section";

/** Which DataLab this is: profile, version, database and catalog. */
export function AboutSection({ health }: { health?: Health }) {
  // While the catalog isn't ready: why it's empty, and what happens next.
  // The real DataLab's: also what the database has that the knowledge base doesn't yet.
  const empty = health?.catalog_state !== undefined && health.catalog_state !== "ready";
  const catalog = useQuery({
    queryKey: ["catalog-status", health?.catalog_state],
    queryFn: api.catalogStatus,
    enabled: empty || health?.profile === "real",
  });
  const detail = empty ? catalog.data?.detail : null;
  const gaps = catalog.data?.from_database;
  const added = gaps ? gaps.tables.length : 0;
  return (
    <Section title="About this DataLab">
      <dl className="mt-3 grid grid-cols-[10rem_1fr] gap-y-1.5 text-sm">
        <dt className="text-muted">Profile</dt>
        <dd>{health?.profile === "practice" ? "Practice (synthetic data only)" : "Real data"}</dd>
        <dt className="text-muted">Version</dt>
        <dd>{health?.version}</dd>
        <dt className="text-muted">Database</dt>
        <dd>{health?.database_configured ? "Configured" : "Not configured"}</dd>
        <dt className="text-muted">Catalog</dt>
        <dd>
          {health?.catalog_tables.toLocaleString()} tables and views
          {detail && <p className="mt-1 text-[13px] text-muted">{detail}</p>}
          {gaps && (added > 0 || gaps.columns > 0) && (
            <p className="mt-1 text-[13px] text-muted" title={gaps.tables.join("\n")}>
              {added > 0 && `${added.toLocaleString()} ${added === 1 ? "table" : "tables"}`}
              {added > 0 && gaps.columns > 0 && " and "}
              {gaps.columns > 0 && `${gaps.columns.toLocaleString()} ${gaps.columns === 1 ? "column" : "columns"}`}
              {" come from the database and aren't in the knowledge base yet. "}
              Ask the maintainer to refresh its catalog.
            </p>
          )}
          {gaps?.problem && (
            <p className="mt-1 text-[13px] text-muted">
              DataLab couldn't read the database's own catalog, so tables added since the knowledge base&apos;s
              catalog was refreshed may be missing: {gaps.problem}
            </p>
          )}
        </dd>
      </dl>
    </Section>
  );
}
