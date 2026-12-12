# Zod v4 accepts invalid data in recursive validation

We validate graphs whose objects can point back to one another. In some schemas
that use `.catch()` or `z.union()`, Zod reports success even though a required
value in the graph fails validation. It happens when one branch visits an object
before a node it points back to has finished validation, that node later fails,
and another branch then encounters the same object. We see it in both sync and
async validation, with invalid fields as well as custom validation failures.

Please make validation report the failure when the later branch still reaches
invalid data. A fallback should only recover the failure it handles, and a union
should still succeed if an option genuinely matches. Valid cycles and shared
references should continue to work.
