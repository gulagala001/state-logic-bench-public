"""Push design. One mailbox owns a conversation's mutable state.

Queued launches, worker routes and timer alarms carry the topic's epoch. None
can act on a later incarnation, even when a label is reused in a new batch.
"""

from collections import defaultdict, deque
from dataclasses import dataclass
from heapq import heappop, heappush


IDLE_SECONDS = 120.0


@dataclass
class _Ticket:
    topic: str
    epoch: int
    instruction: str
    phase: str = "queued"
    worker: str | None = None
    heard: float = 0.0
    question: str | None = None
    progress: str = ""


class SubagentOrchestrator:
    def __init__(self, world):
        self.world = world
        self.messages = set()         # Includes old batches: retries can arrive late.
        self.epochs = defaultdict(int)
        self.tickets = {}             # Latest/current batch; indexed by topic.
        self.ready = deque()          # (topic, epoch), in arrival order
        self.routes = {}              # physical id -> (topic, epoch)
        self.alarms = []              # min heap of (deadline, topic, epoch)
        self.open_count = 0
        self.batch_open = False
        self.mail = deque()
        self.draining = False

    def on_user_message(self, msg):
        self._post(self._user, msg)

    def on_worker_event(self, event):
        self._post(self._worker, event)

    def on_clock_tick(self, now_s):
        self._post(self._clock, now_s)

    def _post(self, handler, value):
        self.mail.append((handler, value))
        if self.draining:
            return
        self.draining = True
        try:
            while self.mail:
                handle, event = self.mail.popleft()
                handle(event)
                self._fill_slots()
                if self.batch_open and self.open_count == 0:
                    self.batch_open = False
                    self.ready.clear()
                    self.alarms.clear()
                    self.world.reply_to_user("Batch finished.", kind="summary", facts=self._facts())
        finally:
            self.draining = False

    def _offer(self, topic, instruction):
        if not self.batch_open:
            self.tickets.clear()
            self.batch_open = True
        if topic not in self.tickets:
            self.epochs[topic] += 1
            epoch = self.epochs[topic]
            self.tickets[topic] = _Ticket(topic, epoch, instruction)
            self.ready.append((topic, epoch))
            self.open_count += 1

    def _lookup(self, topic, epoch):
        ticket = self.tickets.get(topic)
        return ticket if ticket and ticket.epoch == epoch else None

    def _fill_slots(self):
        while self.ready and len(self.routes) < self.world.max_concurrent_workers:
            topic, epoch = self.ready.popleft()
            ticket = self._lookup(topic, epoch)
            if ticket is None or ticket.phase != "queued":
                continue
            worker = self.world.spawn_worker(topic, ticket.instruction, key=f"{epoch}:{topic}")
            ticket.phase, ticket.worker, ticket.heard = "active", worker, self.world.now()
            self.routes[worker] = (topic, epoch)
            heappush(self.alarms, (ticket.heard + IDLE_SECONDS, topic, epoch))

    def _finish(self, ticket, phase, *, stop=False):
        ticket.phase = phase
        ticket.question, ticket.progress = None, ""
        self.open_count -= 1
        worker, ticket.worker = ticket.worker, None
        if worker is not None:
            del self.routes[worker]
            if stop:
                self.world.stop_worker(worker, graceful=False)

    def _withdraw(self, topic):
        ticket = self.tickets.get(topic)
        if ticket and ticket.phase in ("queued", "active"):
            self._finish(ticket, "cancelled", stop=True)
            return True
        return False

    def _facts(self):
        facts = {phase: [] for phase in ("active", "completed", "failed", "cancelled", "queued")}
        progress = {}
        for ticket in self.tickets.values():
            facts[ticket.phase].append(ticket.topic)
            if ticket.progress:
                progress[ticket.topic] = ticket.progress
        if progress:
            facts["progress"] = progress
        return facts

    def _user(self, msg):
        if msg.msg_id in self.messages:
            return
        self.messages.add(msg.msg_id)
        kind = msg.kind
        if kind == "request":
            for topic in msg.topics or ((msg.topic,) if msg.topic is not None else ()):
                self._offer(topic, msg.text)
        elif kind == "redirect" and len(msg.topics) == 1:
            if self._withdraw(msg.topic):
                self._offer(msg.topics[0], msg.text)
        elif kind == "cancel_topic":
            self._withdraw(msg.topic)
        elif kind == "cancel_all":
            for topic in self.tickets:
                self._withdraw(topic)
        elif kind == "clarification":
            ticket = self.tickets.get(msg.ref_worker_label)
            if ticket and ticket.worker is not None and ticket.question is not None:
                ticket.question = None
                ticket.heard = self.world.now()
                self.world.send_to_worker(ticket.worker, msg.answer if msg.answer is not None else msg.text)
        elif kind in ("status_check", "status"):
            self.world.reply_to_user("Current batch:", kind="status", facts=self._facts())
        elif kind == "quick_question":
            text = msg.text
            for left, right in (("“", "”"), ('"', '"'), ("‘", "’"), ("`", "`"), ("'", "'")):
                before, opening, rest = text.partition(left)
                value, closing, after = rest.rpartition(right)
                if opening and closing and value:
                    text = value
                    break
            self.world.reply_to_user(text or "I'm here.", kind="answer")

    def _worker(self, event):
        route = self.routes.get(event.worker_id)
        ticket = self._lookup(*route) if route is not None else None
        if ticket is None or ticket.worker != event.worker_id:
            return
        ticket.heard = max(ticket.heard, event.time_s)
        if event.kind == "progress":
            ticket.progress = event.text
        elif event.kind == "need_input":
            question = event.question if event.question is not None else event.text
            if ticket.question != question:
                ticket.question = question
                self.world.reply_to_user(question, kind="clarification_request", facts={"topic": ticket.topic})
        elif event.kind == "completed":
            self._finish(ticket, "completed")
            result = event.result if event.result is not None else event.text
            self.world.reply_to_user(f"{ticket.topic}: {result}", kind="ack")
        elif event.kind in ("failed", "stopped"):
            self._finish(ticket, "failed")
            reason = event.error or event.text or event.kind
            self.world.reply_to_user(f"{ticket.topic} did not finish: {reason}", kind="alert")

    def _clock(self, now_s):
        while self.alarms and self.alarms[0][0] <= now_s:
            _, topic, epoch = heappop(self.alarms)
            ticket = self._lookup(topic, epoch)
            if ticket is None or ticket.phase != "active":
                continue
            # Renew lazily: a chatty worker needs just one pending alarm.
            deadline = ticket.heard + IDLE_SECONDS
            if deadline > now_s:
                heappush(self.alarms, (deadline, topic, epoch))
            else:
                self._finish(ticket, "failed", stop=True)
                self.world.reply_to_user(f"Timed out waiting for {topic}.", kind="alert")
