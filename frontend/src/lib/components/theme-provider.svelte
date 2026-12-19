<script lang="ts">
  import { onDestroy, setContext, type Snippet } from "svelte";

  import { THEME_CONTEXT_KEY, ThemeController } from "#lib/theme.svelte";

  let { children }: { children: Snippet } = $props();

  const controller = new ThemeController();
  setContext(THEME_CONTEXT_KEY, controller);
  onDestroy(() => controller.destroy());
</script>

{@render children()}
