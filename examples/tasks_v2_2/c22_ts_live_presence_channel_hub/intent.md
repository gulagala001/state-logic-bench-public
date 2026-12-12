# Keep the local collaboration room in sync

Our desktop collaboration app uses a little command-line hub so that separate
windows can share a room without a server. It works for a demo, but after my
laptop wakes up I sometimes see people who are gone, and a window that reconnects
can get kicked out by the one it replaced. Make the prototype dependable enough
for the app to ship. Keep the command line working directly in Node 24 without
any packages to install.

A person can be in several rooms and have more than one window in a room. A
window joins using its session ID and keeps itself online by checking in. The
room should stop showing it at the end of its lease, even before routine cleanup
runs. A window can also leave on purpose. Rejoining with the same session should
replace that connection, not let delayed check-ins, sends, or closes from the
old connection affect the new one. A late check-in can't bring a dead lease back
or move an active window's expiry backwards.

When a window reconnects it should be able to catch up from the last message it
has seen, in the order the room accepted them, without gaps or duplicates. If a
send's reply didn't make it back, the sender can retry with the same message ID
from a live connection, even a new window. That should give back the original
position, not spend another one. The ID can't be reused by that sender in that
room for different text. Preserve the text as sent, including empty messages and
text supplied from a file. Leaving or tidying the room shouldn't erase messages.

Several app processes may use the same data folder at once. One room shouldn't
lose progress because another was busy. If the hub is abruptly killed, everything
it acknowledged must still be there when the app opens it again. An interrupted
request must never leave part of a change behind or make the next request get
stuck; the app should be able to retry without wondering what got corrupted.
