import * as svelte from "prettier-plugin-svelte";

export default {
  // The width ruff holds the Python to.
  printWidth: 100,
  plugins: [svelte],
  overrides: [
    { files: "*.svelte", options: { parser: "svelte" } },
    // A comma after the last entry is an error to the stricter JSON-with-comments readers.
    { files: "*.jsonc", options: { trailingComma: "none" } },
  ],
};
