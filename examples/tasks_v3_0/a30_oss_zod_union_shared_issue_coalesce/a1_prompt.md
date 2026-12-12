# A1 — Read a Zod v4 union diagnostic

A form renderer shows `error.issues` from `safeParse`. A single invalid field can
appear inside every option of a union, and the report becomes hard to use when
one choice contains another. Read the pinned `workspace/` as it stands. Do not
patch it. Submit `a1_submission.json` according to `a1_schema.json`.

## Predictions

For each case in `a1_scenarios.json`, predict the **checkout's** observable
outcome and set `violates_contract` separately. Use the Zod v4 classic public
API and `safeParse` unless the case specifies `safeParseAsync`.

The intended diagnostic distinguishes an error common to *all* alternatives
from errors that depend on the alternative. A common issue belongs once in the
report, not once per option. If one alternative has no other failure, the
common issues suffice; otherwise the union still explains the option-specific
failures. Errors are not interchangeable just because their display text
matches. Apply this also to exclusive unions with no match. Successful
choices, competing matches in an exclusive union, and the diagnostic from a
single type-matching option whose check failed retain their usual meaning.

**Reading the tokens.** Use the ordered outer `error.issues` array, joining its
entries with `__`. Paths are uppercase segments separated by `_`, with `ROOT`
for `[]`; a literal `.` within a key is written `_DOT_`. Keep array indices.

- `TYPE_path`, `VALUE_path`, `MIN_path`, `CUSTOM_path` stand for `invalid_type`,
  `invalid_value`, `too_small`, `custom` respectively.
- `U_path_2x1` is an `invalid_union` at `path` with two issues directly in its
  first option's error list and one in its second. Other widths work the same
  way. If additional `invalid_union` issues occur *inside* option lists,
  append `__INNER_n` to the whole token, where `n` counts those occurrences at
  all depths, counting each appearance. Do not count outer issues in `n`.
- Cases marked **branch-detail view** spell out each option list instead of
  its width: `U_path__first__OR__second` (and so on). Use the issues' own
  paths in each list; include the uppercase `expected` type in `TYPE` entries,
  e.g. `TYPE_BOOLEAN_ENABLED`. `_AND_` separates issues within one list.
- `X_path_0x2`, for example, means an exclusive union reported multiple
  matches, with option indices `[0, 2]` (zero-based).
- `OK` means ordinary success. For cases that inspect the output, use the
  named `OK_…` token if the data meets the stated check, or `OK_OTHER` for
  success with different data. A rejection uses the issue tokens above.

## Executable reproducer

Include **one** standalone TypeScript `node:test` test in `repro_test.content`,
with `repro_test.path` set to `slb-tests/slb-a1-repro.test.ts`. Name the test
`repro_shared_union_issue_coalescing`. From this path you can import the public
API as `import * as z from '../packages/zod/src/v4/index.ts';`. The harness
runs Node 24 with the checkout's source resolver. No package installation is
needed.

Exercise the reported problem and assert the intended public diagnostic: the
assertion must fail in the test body on this checkout and pass once the defect
is repaired. Do not inspect source files, versions, external state, or private
Zod properties. Submit predictions and the test, not a production patch.
