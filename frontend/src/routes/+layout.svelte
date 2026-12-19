<script lang="ts">
  import "../app.css";

  import { QueryClient, QueryClientProvider } from "@tanstack/svelte-query";
  import type { Snippet } from "svelte";

  import AppShell from "#lib/components/app-shell.svelte";
  import ThemeProvider from "#lib/components/theme-provider.svelte";

  let { children }: { children: Snippet } = $props();

  const queryClient = new QueryClient({
    defaultOptions: {
      queries: {
        retry: 1,
        staleTime: 30000,
        refetchOnWindowFocus: false,
      },
    },
  });
</script>

<QueryClientProvider client={queryClient}>
  <ThemeProvider>
    <AppShell>
      {@render children()}
    </AppShell>
  </ThemeProvider>
</QueryClientProvider>
