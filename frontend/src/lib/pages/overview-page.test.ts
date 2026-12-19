import { render, screen } from "@testing-library/svelte";
import { afterEach, describe, expect, it, vi } from "vitest";

import OverviewHarness from "#test/overview-harness.svelte";

describe("OverviewPage", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("renders library cards and reports API metadata from the backend", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        new Response(
          JSON.stringify({
            api_version: "v1",
            api_prefix: "/api/v1",
            app_name: "Music Library Manager",
            environment: "test",
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        ),
      ),
    );

    render(OverviewHarness);

    expect(screen.getByRole("heading", { name: "Overview" })).toBeInTheDocument();
    expect(screen.getByText("Import review")).toBeInTheDocument();
    expect(await screen.findByText("API v1 connected")).toBeInTheDocument();
    expect(screen.getByText(/Music Library Manager/)).toBeInTheDocument();
  });

  it("shows a safe error state when the backend is unavailable", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response("unavailable", { status: 503 })));

    render(OverviewHarness);

    expect(await screen.findByText("API status unavailable")).toBeInTheDocument();
  });
});
