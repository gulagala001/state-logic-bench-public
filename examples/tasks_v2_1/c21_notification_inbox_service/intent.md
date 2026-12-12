# Keep my notification inbox in sync across devices

I get mentions, alerts, and invitations on both my phone and my laptop.
The prototype works when I try it alone. Keep its HTTP interface and launch
options so the apps don't have to change, and use the supplied database path.

A producer may retry when it misses our reply. The same notification for the
same user should still be one inbox item and, if eligible, one push. Don't let
someone reuse an ID to replace the original message. Different users can use
the same ID without stepping on each other.

Muting a channel is about quieting the device, not losing the message. Keep
showing new items in the inbox while it is muted. Only high-priority items
accepted while their channel is unmuted are eligible for a push. Unmuting
shouldn't send the old items, and a later mute doesn't undo an accepted push.

Opening the inbox shouldn't mark anything read. I can read one item without
reading its neighbors, or clear everything up through the cursor my device
last saw. If an old or repeated clear arrives late, don't undo anything read
on another device. A clear must not cover messages newer than that view,
even if a device sends a cursor ahead of anything that exists yet.

The push gateway can run slowly, fail for a while, or take a push and then
lose its reply. Keep the item and let eligible pushes recover when the gateway
is healthy, through retries or background delivery. The gateway recognizes
retries with the same delivery key; don't ring the phone twice. Let me check
on a push without making the inbox wait for the gateway to reply.
One user's slow push must not hold up another user's inbox, changes, or pushes.

We sometimes have to kill the service without warning. Keep the notifications
we've accepted, the read progress and mutes we've recorded, and the work that's
still owed to the gateway. After a restart, pick up where we left off without
sending a second push for something that already went out.
