<script lang="ts">
  import type { Snippet } from "svelte";
  import type { HTMLButtonAttributes } from "svelte/elements";

  import { cn } from "#lib/utils";

  import {
    buttonVariants,
    type ButtonSize,
    type ButtonVariant,
  } from "./button-variants";

  let {
    variant = "default",
    size = "default",
    class: className,
    children,
    ...rest
  }: {
    variant?: ButtonVariant;
    size?: ButtonSize;
    class?: string;
    children?: Snippet;
  } & Omit<HTMLButtonAttributes, "class"> = $props();
</script>

<button class={cn(buttonVariants({ variant, size }), className)} {...rest}>
  {#if children}
    {@render children()}
  {/if}
</button>
