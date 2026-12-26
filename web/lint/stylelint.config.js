export default {
  extends: ["stylelint-config-standard"],
  // ui-kit is its own repository with its own gate.
  ignoreFiles: ["../src/lib/kit/**"],
  rules: {
    // Tailwind's own at-rules, which the standard set does not know.
    "at-rule-no-unknown": [true, { ignoreAtRules: ["theme", "custom-variant"] }],
    // Tailwind inlines an import written as a string and leaves a url() one
    // to the browser, where the package name resolves to nothing.
    "import-notation": "string",
    // Kebab case, with the one double dash Tailwind puts before a text size's
    // companion value (--text-s--line-height).
    "custom-property-pattern": "^[a-z][a-z0-9]*(-[a-z0-9]+)*(--[a-z0-9]+(-[a-z0-9]+)*)?$",
  },
};
