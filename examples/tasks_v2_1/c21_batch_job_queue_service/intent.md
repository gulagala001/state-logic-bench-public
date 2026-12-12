# Keep the batch jobs moving

We use this queue for things like formatting exports and building reports.
The prototype works when I run one worker by hand. I need to be able to leave
several workers running without babysitting them or keeping the client open.

Some jobs take longer than we expect. A worker that's still making progress
should be able to renew its lease. Only one worker should hold a valid lease
on a job at a time. If that worker disappears, let another pick up the job when
its lease runs out. Don't let the old worker report success or failure later.
Give jobs a chance to recover from failures, but stop retrying at their limit
and keep the dead-lettered jobs where we can see what went wrong.

Clients retry submissions when they lose a connection. The same submission
under the same job ID is still one job. If someone reuses that ID for different
work, tell them rather than quietly replacing anything.

Sometimes we decide an export isn't needed anymore. Cancelling it should stop
it from being picked up or marked done later, even if a worker was already at
it. If it finished before we got there, leave it finished.

The downstream service needs to hear when a job finishes or is dead-lettered.
Keep trying if the receiver is temporarily unavailable, without making it act
on the same outcome twice. A slow callback for one queue shouldn't hold up
submissions, workers, or notifications on another queue.

We restart this thing during deploys, and sometimes it gets killed outright.
Don't lose queued or leased jobs, recorded outcomes, cancellations, or any
notifications we still owe. Keep the starter's HTTP routes and command-line
options so our clients and workers still work. Use `--db` to store the state.
