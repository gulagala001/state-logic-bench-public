# Finish the sensor history collector

The workshop has several devices sending measurements. The prototype
is enough for a quick check with one device and one complete report.
Keep the interface used by our devices and monitoring page. The
launch options are already in use; use the supplied database path.

At the same sample time some devices send temperature first and
humidity later. The monitoring page should show one point with what
we know so far. When staff correct a measurement, the corrected
field should change without losing the other readings at that time.
Two devices sampling at the same time are still separate devices.

Do not make devices coordinate submissions with one another.
Reports for the same point may arrive together with different
fields, and a monitoring page may read while reports arrive.
Don't hide a failed write behind a successful reply, or refuse
legitimate concurrent reports to avoid losing data.

Devices may resend a report when a connection goes away. If that
report was already accepted, it is not a fresh correction, even
when an operator changed one of its fields in the meantime.
Don't silently treat different readings under the same report ID
as if they had already been saved.

We restart the collector during upgrades and sometimes it just
dies. Once we have been told a report is in, its effects should
still be there, and waiting devices should be able to resume.

Keep the dashboard able to request a history window without
changing which point or value it sees for the same series.
