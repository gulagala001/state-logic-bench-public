# Keep my unfinished forms safe across tabs

I often leave a form open and come back to it in another tab.
The form saves my work locally so I can pick it up without starting over.
Right now a late autosave from the old tab can wipe out the newer draft.
Make the prototype reliable enough for the form to use in the background.
Keep its command line working directly in Node, with nothing to install.

A form starts empty, and I should be able to read it back just as I left it.
That includes blank text and formatting, whether the text came from the form
or from a file. Reopening the same tab should remember its session,
without confusing it with another tab that opened the same form.

A tab should save against the draft it actually saw. If someone has already
changed it, tell the tab that it's behind and how to catch up, without
silently replacing the newer work. Keep an ordered history of accepted
changes so I can tell what happened, not a record of attempted saves.

When the app misses a reply, it may send the same request again.
That should report the result of the original save or submission, even if the
form has moved on, without doing it twice. Reusing a request ID for different
work on the same form shouldn't change the form.

Submitting makes a new, final version of the draft I reviewed. An old tab
shouldn't be able to submit a newer draft it hasn't seen, and queued autosaves
must not change a submitted form. I still want to read the final contents
and see its history.

Tabs may save and submit at the same time, including on different forms.
Don't lose one form's progress while saving another. If the app is killed
mid-request, I need to reopen it with the work already acknowledged intact.
I should see a whole draft and be able to retry uncertain work without
introducing duplicate changes or getting stuck.
