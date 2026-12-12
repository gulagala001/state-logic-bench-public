# Zod v4 repeats the same validation error for each union alternative

Our editor validates document nodes with `z.union()`. When a field is wrong in
exactly the same way for every alternative, the editor gets a copy of its error
under each alternative. Nesting unions makes the same child error appear again
and again. Even when a node otherwise fits one alternative, the user sees a list
of unrelated alternatives instead of just the field that needs attention.

Please fix the public validation result. Report a failure common to every
alternative once at its original path. If that alone explains a matching shape's
failure, it should stand on its own; otherwise keep the distinct alternatives'
errors available beside it. Preserve meaningful differences between diagnostics,
and don't change which inputs parse successfully, including recursive inputs.
