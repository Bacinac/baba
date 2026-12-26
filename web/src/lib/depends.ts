// Reading a value inside an effect makes the effect depend on it. Passing it
// here is that read, for a value the effect's body does not use directly.
export const dependsOn: (...values: unknown[]) => void = () => {
  // the read happened at the call
};
