## Python

- Give every function, parameter and result a type. Check and convert data from outside
  once, where it comes in.
- Catch the narrowest exception, and pass an error on with `raise … from …`.
- Use a frozen dataclass for a value with several parts, and `pathlib` for paths. Every date
  has a time zone.
- For an exception to a rule, write `# noqa: RULE - reason` on that line only.
