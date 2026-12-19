<script lang="ts">
  import { QueryClient, QueryClientProvider } from "@tanstack/svelte-query";

  import OverviewPage from "#lib/pages/overview-page.svelte";

  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
    },
  });
</script>

<QueryClientProvider client={queryClient}>
  <OverviewPage />
</QueryClientProvider>
