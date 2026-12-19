<script lang="ts">
  import { resolve } from "$app/paths";
  import type { Snippet } from "svelte";

  import Button from "#lib/components/ui/button.svelte";
  import { getThemeController } from "#lib/theme.svelte";

  let { children }: { children?: Snippet } = $props();

  const theme = getThemeController();
  const navItems = [
    { href: "/", label: "Overview" },
    { href: "/library", label: "Library" },
    { href: "/reviews", label: "Review" },
    { href: "/quality", label: "Quality" },
    { href: "/yandex", label: "Yandex Music" },
    { href: "/service", label: "Service" },
  ] as const;
</script>

<div class="min-h-screen bg-background text-foreground">
  <div class="mx-auto grid min-h-screen max-w-7xl grid-cols-1 md:grid-cols-[220px_1fr]">
    <aside class="border-b bg-muted/40 p-4 md:border-r md:border-b-0">
      <a href={resolve("/")} class="block rounded-md px-3 py-2 text-sm font-semibold tracking-tight">
        Music Library Manager
      </a>
      <nav aria-label="Main navigation" class="mt-6 flex flex-col gap-1">
        {#each navItems as item (item.href)}
          <a
            href={resolve(item.href)}
            class="rounded-md px-3 py-2 text-sm text-muted-foreground transition-colors hover:bg-accent hover:text-accent-foreground"
          >
            {item.label}
          </a>
        {/each}
      </nav>
      <div class="mt-6">
        <Button
          variant="outline"
          size="sm"
          aria-label={`Switch to ${theme.resolvedTheme === "dark" ? "light" : "dark"} theme`}
          onclick={() => theme.toggleTheme()}
        >
          {theme.resolvedTheme === "dark" ? "Light theme" : "Dark theme"}
        </Button>
      </div>
    </aside>
    <main class="p-6">
      {#if children}
        {@render children()}
      {/if}
    </main>
  </div>
</div>
