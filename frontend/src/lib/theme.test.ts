import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { createThemeController } from "#lib/theme.svelte";

function stubMatchMedia(matches: boolean) {
  const listeners = new Map<string, Array<(event: MediaQueryListEvent) => void>>();
  const mediaQuery = {
    matches,
    media: "(prefers-color-scheme: dark)",
    onchange: null,
    addEventListener: vi.fn((event: string, listener: (event: MediaQueryListEvent) => void) => {
      const current = listeners.get(event) ?? [];
      current.push(listener);
      listeners.set(event, current);
    }),
    removeEventListener: vi.fn(),
    addListener: vi.fn(),
    removeListener: vi.fn(),
    dispatchEvent: vi.fn(),
  };
  vi.stubGlobal(
    "matchMedia",
    vi.fn(() => mediaQuery),
  );
  return {
    mediaQuery,
    emitChange(nextMatches: boolean) {
      for (const listener of listeners.get("change") ?? []) {
        listener({ matches: nextMatches } as MediaQueryListEvent);
      }
    },
  };
}

describe("ThemeController", () => {
  beforeEach(() => {
    window.localStorage.clear();
    document.documentElement.className = "";
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("resolves system theme and persists explicit dark/light mode", () => {
    const media = stubMatchMedia(false);
    const controller = createThemeController();

    expect(controller.theme).toBe("system");
    expect(controller.resolvedTheme).toBe("light");
    expect(document.documentElement.classList.contains("dark")).toBe(false);

    controller.setTheme("dark");
    expect(controller.theme).toBe("dark");
    expect(controller.resolvedTheme).toBe("dark");
    expect(document.documentElement.classList.contains("dark")).toBe(true);
    expect(window.localStorage.getItem("mlm-theme")).toBe("dark");

    media.emitChange(true);
    expect(controller.resolvedTheme).toBe("dark");

    controller.toggleTheme();
    expect(controller.theme).toBe("light");
    expect(document.documentElement.classList.contains("dark")).toBe(false);
    controller.destroy();
  });

  it("loads persisted theme and falls back safely without matchMedia", () => {
    vi.stubGlobal("matchMedia", undefined);
    window.localStorage.setItem("mlm-theme", "dark");

    const controller = createThemeController();

    expect(controller.theme).toBe("dark");
    expect(controller.resolvedTheme).toBe("dark");
    expect(document.documentElement.classList.contains("dark")).toBe(true);
    controller.destroy();
  });
});
