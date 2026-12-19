import { fireEvent, render, screen } from "@testing-library/svelte";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import AppShellHarness from "#test/app-shell-harness.svelte";

describe("AppShell", () => {
  beforeEach(() => {
    window.localStorage.clear();
    document.documentElement.className = "";
    vi.stubGlobal("matchMedia", undefined);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("renders navigation links and page content", () => {
    render(AppShellHarness);

    expect(screen.getByRole("link", { name: "Music Library Manager" })).toHaveAttribute("href", "/");
    const nav = screen.getByRole("navigation", { name: "Main navigation" });
    expect(nav).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Overview" })).toHaveAttribute("href", "/");
    expect(screen.getByRole("link", { name: "Library" })).toHaveAttribute("href", "/library");
    expect(screen.getByRole("link", { name: "Review" })).toHaveAttribute("href", "/reviews");
    expect(screen.getByRole("link", { name: "Quality" })).toHaveAttribute("href", "/quality");
    expect(screen.getByRole("link", { name: "Yandex Music" })).toHaveAttribute("href", "/yandex");
    expect(screen.getByRole("link", { name: "Service" })).toHaveAttribute("href", "/service");
    expect(screen.getByText("Test content")).toBeInTheDocument();
  });

  it("toggles the theme from the shell control", async () => {
    render(AppShellHarness);

    const toggle = screen.getByRole("button", { name: "Switch to dark theme" });
    await fireEvent.click(toggle);

    expect(document.documentElement.classList.contains("dark")).toBe(true);
    expect(screen.getByRole("button", { name: "Switch to light theme" })).toBeInTheDocument();
    expect(window.localStorage.getItem("mlm-theme")).toBe("dark");
  });
});
