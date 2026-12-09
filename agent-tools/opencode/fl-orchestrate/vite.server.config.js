import { builtinModules } from "node:module";
import { defineConfig } from "vite";

// The server entry as ONE ES module. Everything of ours is inlined; what the OpenCode host provides stays
// external: it resolves `@opencode/plugin` (and its subpaths) and `effect` to its own instances at load time
// (see the "Packaging And Runtime effect" section of the @opencode/plugin README), so a bundled copy would be a
// second, unshared one. Node built-ins are external too.
export default defineConfig({
  build: {
    target: "node22",
    outDir: "dist",
    emptyOutDir: false,
    minify: false,
    lib: { entry: "index.js", formats: ["es"], fileName: () => "index.js" },
    rollupOptions: {
      external: [/^node:/, ...builtinModules, /^@opencode\/plugin(\/|$)/, /^effect(\/|$)/],
      output: { inlineDynamicImports: true },
    },
  },
});
