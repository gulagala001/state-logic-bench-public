# Keep the team boards trustworthy

We use the board to hand off work between teams. The prototype works when
I run it by myself, but I'd like people to rely on it during a busy shift.
If one team's notification is slow, another team should still be able to
read its board, move cards and check off work.

When two people edit the same version of a card, don't let the second edit
silently undo the first. Tell the person whose copy is stale so they can
refresh and decide what to do. Checking off a subtask is an edit too.

A card isn't done until its subtasks are finished. We archive finished work
so it stays out of the way; an ordinary move shouldn't bring an archived
card back to life, or make us lose the work we already checked off.

Tell the team when a card moves to done or changes hands. If the notification
service is temporarily down, we need to be able to retry without telling
the team the same thing twice.

Clients retry when they miss a reply. Submitting the same card ID on a board
shouldn't make another card or reset the existing one. Retrying an edit with
the same request ID shouldn't change the version again or send another alert.
If an ID is reused for different work, tell the client instead of guessing.

Sometimes the process gets killed, not just restarted politely. Keep the
boards, cards, versions and checked-off work, and don't lose notifications
we still owe or repeat ones the team already got.

Keep the starter's HTTP interface and command-line options so our clients
still work. Use the supplied `--db` path to keep the state.
