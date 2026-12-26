import js from "@eslint/js";
import svelte from "eslint-plugin-svelte";
import globals from "globals";
import ts from "typescript-eslint";

export default ts.config(
  {
    ignores: [
      "build/",
      "demo-dist/",
      ".svelte-kit/",
      "node_modules/",
      // The lint package itself: its configuration sits outside the web's tsconfig.
      "lint/",
      // ui-kit is its own repository with its own gate.
      "src/lib/kit/",
    ],
  },
  js.configs.recommended,
  ...ts.configs.strictTypeChecked,
  ...ts.configs.stylisticTypeChecked,
  ...svelte.configs.recommended,
  {
    languageOptions: {
      globals: { ...globals.browser, ...globals.node },
      parserOptions: {
        projectService: {
          // The word script imports the kit's untyped checker, which a tsconfig
          // entry would put under this project's type check; the demo's network
          // layer is a classic script the page loads before the application.
          allowDefaultProject: ["src/lib/i18n/words.mjs", "static/demo-net.js"],
        },
        tsconfigRootDir: process.cwd(),
        extraFileExtensions: [".svelte"],
      },
    },
  },
  {
    files: ["**/*.svelte", "**/*.svelte.ts", "**/*.svelte.js"],
    languageOptions: { parserOptions: { parser: ts.parser } },
  },
  {
    rules: {
      // A number has one string form, which is the one a template wants;
      // String() around each would tell neither a reader nor the compiler more.
      "@typescript-eslint/restrict-template-expressions": ["error", { allowNumber: true }],
      // An empty string (an unset variable compose passes through, an empty
      // header or form field) means absent, and ?? would take it for a value.
      "@typescript-eslint/prefer-nullish-coalescing": [
        "error",
        { ignorePrimitives: { string: true } },
      ],
    },
  },
  {
    // The Node tests beside the Python ones sit outside any tsconfig.
    files: ["**/*.test.mjs"],
    extends: [ts.configs.disableTypeChecked],
  },
);
