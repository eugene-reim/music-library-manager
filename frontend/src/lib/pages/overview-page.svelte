<script lang="ts">
  import { createQuery } from "@tanstack/svelte-query";

  import { getMeta, type MetaResponse } from "#lib/api/client";

  const meta = createQuery<MetaResponse>(() => ({
    queryKey: ["meta"],
    queryFn: getMeta,
  }));

  const cards = [
    {
      title: "Library",
      description: "Artists, releases and recording versions from the catalog.",
    },
    {
      title: "Import review",
      description: "Questionable imports awaiting manual approval, rejection or requeue.",
    },
    {
      title: "Quality upgrades",
      description: "Lossy candidates that can be improved from permitted sources.",
    },
    {
      title: "Yandex Music",
      description: "Favorites comparison and one-way synchronization status.",
    },
  ];
</script>

<section class="space-y-6">
  <header class="space-y-2">
    <h1 class="text-2xl font-semibold tracking-tight">Overview</h1>
    <p class="text-muted-foreground">
      Foundation status and main sections of the music library service.
    </p>
  </header>

  <div class="grid gap-4 md:grid-cols-2 xl:grid-cols-4">
    {#each cards as card (card.title)}
      <article class="rounded-xl border bg-card p-5 text-card-foreground shadow-sm">
        <h2 class="font-medium">{card.title}</h2>
        <p class="mt-1 text-sm text-muted-foreground">{card.description}</p>
      </article>
    {/each}
  </div>

  <section
    aria-label="API status"
    class="rounded-xl border bg-card p-5 text-card-foreground shadow-sm"
  >
    <h2 class="font-medium">API status</h2>
    {#if meta.isPending}
      <p class="mt-1 text-sm text-muted-foreground">Checking backend connection...</p>
    {:else if meta.isError}
      <p class="mt-1 text-sm text-muted-foreground">API status unavailable</p>
    {:else}
      <p class="mt-1 text-sm text-muted-foreground">
        API {meta.data?.api_version ?? "unknown"} connected
      </p>
      <p class="mt-1 text-xs text-muted-foreground">
        {meta.data?.app_name ?? "Music Library Manager"} ({meta.data?.environment ?? "unknown"})
      </p>
    {/if}
  </section>
</section>
