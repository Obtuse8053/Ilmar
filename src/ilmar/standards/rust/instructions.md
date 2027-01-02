## Rust

- Return a `Result` whose error says what failed. Use `unwrap` only in tests, and `expect`
  only where its message explains why it cannot fail.
- Write no `unsafe` code unless the task needs it. Then explain in a `// SAFETY:` comment
  why it is sound.
- Keep items private or `pub(crate)` unless another crate uses them. Document public ones,
  with their errors.
- For an exception to a lint, use `#[expect(…, reason = "…")]` on the smallest item.
- Keep a function at 60 lines or fewer and its `clippy::cognitive_complexity` at 8 or less.
