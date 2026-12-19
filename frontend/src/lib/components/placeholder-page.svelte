<script lang="ts">
  let { title, description }: { title: string; description: string } = $props();
</script>

<section class="space-y-4">
  <h1 class="text-2xl font-semibold tracking-tight">{title}</h1>
  <p class="max-w-2xl text-muted-foreground">{description}</p>
</section>
