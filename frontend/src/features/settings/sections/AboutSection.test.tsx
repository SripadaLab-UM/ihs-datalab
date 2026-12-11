import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, expect, it, vi } from "vitest";

import { api, type Health } from "@/api/client";

import { AboutSection } from "./AboutSection";

vi.mock("@/api/client", () => ({ api: { catalogStatus: vi.fn() } }));

const health: Health = {
  status: "ok",
  version: "0.1.0",
  profile: "practice",
  database_configured: true,
  catalog_tables: 0,
};

function wrap(children: ReactNode) {
  return <QueryClientProvider client={new QueryClient()}>{children}</QueryClientProvider>;
}

beforeEach(() => vi.mocked(api.catalogStatus).mockReset());

it("says why the catalog is empty, and what happens next, from the signed-in route", async () => {
  const detail = "DataLab builds it (metadata only) the first time it connects to the database.";
  vi.mocked(api.catalogStatus).mockResolvedValue({ state: "building", tables: 0, detail });
  render(wrap(<AboutSection health={{ ...health, catalog_state: "building" }} />));
  expect(await screen.findByText(detail)).toBeTruthy();
});

it("asks for nothing more once the catalog has tables", () => {
  render(wrap(<AboutSection health={{ ...health, catalog_tables: 12, catalog_state: "ready" }} />));
  expect(screen.getByText("12 tables and views")).toBeTruthy();
  expect(api.catalogStatus).not.toHaveBeenCalled();
});

it("says which tables came from the database rather than the knowledge base", async () => {
  vi.mocked(api.catalogStatus).mockResolvedValue({
    state: "ready",
    tables: 940,
    detail: null,
    from_database: {
      tables: ["IHS_2026.GH_SLEEP", "IHS_2026.GH_TS_STEPS"],
      columns: 0,
      read_at: "2026-12-11T12:00:00+00:00",
      problem: null,
    },
  });
  render(wrap(<AboutSection health={{ ...health, profile: "real", catalog_tables: 940, catalog_state: "ready" }} />));
  expect(await screen.findByText(/2 tables come from the database/)).toBeTruthy();
});

it("says when the database's own catalog couldn't be read", async () => {
  vi.mocked(api.catalogStatus).mockResolvedValue({
    state: "ready",
    tables: 909,
    detail: null,
    from_database: { tables: [], columns: 0, read_at: null, problem: "OSError: no route to host" },
  });
  render(wrap(<AboutSection health={{ ...health, profile: "real", catalog_tables: 909, catalog_state: "ready" }} />));
  expect(await screen.findByText(/no route to host/)).toBeTruthy();
});
