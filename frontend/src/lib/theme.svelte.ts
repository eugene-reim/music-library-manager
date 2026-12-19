import { getContext } from "svelte";

export type Theme = "light" | "dark" | "system";
export type ResolvedTheme = "light" | "dark";

export const THEME_CONTEXT_KEY = Symbol("theme");
const STORAGE_KEY = "mlm-theme";

function readStoredTheme(): Theme {
  if (typeof window === "undefined") {
    return "system";
  }
  try {
    const stored = window.localStorage.getItem(STORAGE_KEY);
    if (stored === "light" || stored === "dark" || stored === "system") {
      return stored;
    }
  } catch {
    // Storage can be unavailable in privacy modes.
  }
  return "system";
}

function systemPrefersDark(): boolean {
  if (typeof window === "undefined" || typeof window.matchMedia !== "function") {
    return false;
  }
  return window.matchMedia("(prefers-color-scheme: dark)").matches;
}

export class ThemeController {
  theme = $state<Theme>("system");
  systemDark = $state(false);
  resolvedTheme = $derived<ResolvedTheme>(
    this.theme === "system" ? (this.systemDark ? "dark" : "light") : this.theme,
  );
  mediaQuery: MediaQueryList | null = null;
  onSystemChange = (event: MediaQueryListEvent) => {
    this.systemDark = event.matches;
    this.apply();
  };

  constructor() {
    this.theme = readStoredTheme();
    this.systemDark = systemPrefersDark();
    if (typeof window !== "undefined" && typeof window.matchMedia === "function") {
      this.mediaQuery = window.matchMedia("(prefers-color-scheme: dark)");
      this.systemDark = this.mediaQuery.matches;
      this.mediaQuery.addEventListener?.("change", this.onSystemChange);
    }
    this.apply();
  }

  setTheme(theme: Theme): void {
    this.theme = theme;
    if (typeof window !== "undefined") {
      try {
        window.localStorage.setItem(STORAGE_KEY, theme);
      } catch {
        // Storage can be unavailable in privacy modes.
      }
    }
    this.apply();
  }

  toggleTheme(): void {
    this.setTheme(this.resolvedTheme === "dark" ? "light" : "dark");
  }

  apply(): void {
    if (typeof document !== "undefined") {
      document.documentElement.classList.toggle("dark", this.resolvedTheme === "dark");
    }
  }

  destroy(): void {
    this.mediaQuery?.removeEventListener?.("change", this.onSystemChange);
  }
}

export function createThemeController(): ThemeController {
  return new ThemeController();
}

export function getThemeController(): ThemeController {
  return getContext<ThemeController>(THEME_CONTEXT_KEY);
}
