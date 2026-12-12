# Who is still waiting for that agent?
Build Inbox in solution.py for several teams of agents. Any agent can ask a descendant for work, even across levels.
Keep each request with its actual caller, not the worker's spawn parent. Multiple calls to one worker are independent.
Show the responsible agent a pending card immediately. Only they get the reply, verbatim, to sign off with one click.
Let the team lead see outstanding requests and take any over, even before the reply. Taking over is not approval.
Choose which other online superiors of the responsible agent get that same takeover option. Nobody else gets a card.
If the responsible agent disconnects, immediately choose an online superior to carry on. Reconnecting never takes work back.
Old controls must not work after ownership changes or their viewer disconnects. Keep unaffected controls usable.
The host can redeliver requests and replies; a reply can even beat registration. Never lose work or reopen signed-off work.
A lead needs the team's complete record of replies, but only once every registered request in that team has been signed off.
Context replacement must preserve work and controls, even halfway through a handoff. One team's delay cannot hold up another.
Design the routing, controls and recovery mechanism. Use Python's standard library and the workbench boundary in contract.py.
