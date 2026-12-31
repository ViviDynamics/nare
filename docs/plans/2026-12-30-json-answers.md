# Extracting one JSON answer

Issue #428

## Scope

Read a document after prose containing placeholders. For a finished answer,
allow a correction to the final run of closing brackets. Keep the original
reply and make each recovery visible to callers. Leave tool arguments,
session files and the strict JSON loader alone.

## Assumptions

- A syntax error within a document must never promote a nested value.
- A missing value, quote or opening delimiter cannot be inferred.
- The recovered document must pass duplicate key, schema and caller checks.

## Tasks

- [x] Skip prose placeholders and reject ambiguous documents, including two fenced answers.
- [ ] Test final closers against cutoffs, malformed values and clipped outer containers.
- [ ] Report recovery once per reply and verify the original transcript, checks and corrections.
