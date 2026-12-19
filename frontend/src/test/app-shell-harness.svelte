<script lang="ts">
  import AppShell from "#lib/components/app-shell.svelte";
  import ThemeProvider from "#lib/components/theme-provider.svelte";
</script>

<ThemeProvider>
  <AppShell>
    <p>Test content</p>
  </AppShell>
</ThemeProvider>
