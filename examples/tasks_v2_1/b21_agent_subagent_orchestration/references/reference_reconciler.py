"""A desired/observed-state controller. Inputs edit the plan or observations;
only reconciliation issues physical commands. There is no event dispatch queue
or prescribed lifecycle transition table. Pending work is simply a difference
between two sets, recomputed each pass (also on an otherwise empty tick).
"""

from dataclasses import dataclass


@dataclass
class _Observation:
    topic: str
    heard_at: float
    progress: str = ""
    question: str | None = None
    published_question: str | None = None
    terminal: str | None = None
    detail: str = ""


class SubagentOrchestrator:
    def __init__(self, world):
        self.world = world
        self.seen_ids = set()
        self.batch = 0
        self.summarized = True
        self.wanted = {}            # topic -> instruction, in request order
        self.observed = {}          # physical id -> last known condition
        self.receipts = {}          # retired topic -> final disposition
        self.answers = {}           # worker id -> (question, answer)

    def _snapshot(self):
        live = [o.topic for o in self.observed.values()]
        running = set(live)
        facts = {
            "active": live,
            "queued": [t for t in self.wanted if t not in running],
            **{k: [t for t, outcome in self.receipts.items() if outcome == k]
               for k in ("completed", "failed", "cancelled")},
        }
        progress = {o.topic: o.progress for o in self.observed.values() if o.progress}
        if progress:
            facts["progress"] = progress
        return facts

    def on_user_message(self, msg):
        if msg.msg_id in self.seen_ids:
            return
        self.seen_ids.add(msg.msg_id)
        if msg.kind == "request":
            topics = msg.topics or ((msg.topic,) if msg.topic is not None else ())
            if topics and self.summarized:
                self.receipts.clear()
                self.batch += 1
                self.summarized = False
            for topic in topics:
                if topic not in self.receipts:
                    self.wanted.setdefault(topic, msg.text)
        elif msg.kind == "cancel_all":
            self.receipts.update(dict.fromkeys(self.wanted, "cancelled"))
            self.wanted.clear()
        elif msg.kind in ("redirect", "cancel_topic") and msg.topic in self.wanted:
            if msg.kind == "cancel_topic" or len(msg.topics) == 1:
                del self.wanted[msg.topic]
                self.receipts[msg.topic] = "cancelled"
                if msg.kind == "redirect" and msg.topics[0] not in self.receipts:
                    self.wanted.setdefault(msg.topics[0], msg.text)
        elif msg.kind == "clarification":
            for worker, observed in self.observed.items():
                if observed.topic == msg.ref_worker_label and observed.question is not None:
                    answer = msg.answer if msg.answer is not None else msg.text
                    self.answers[worker] = (observed.question, answer)
                    break
        self._reconcile(self.world.now())
        if msg.kind in ("status_check", "status"):
            self.world.reply_to_user("Batch status:", kind="status", facts=self._snapshot())
        elif msg.kind == "quick_question":
            # Echo a quoted value without normalizing its whitespace or case.
            text = msg.text
            for left, right in (("“", "”"), ('"', '"'), ("‘", "’"), ("`", "`"), ("'", "'")):
                start, end = text.find(left), text.rfind(right)
                if 0 <= start < end and text[start + 1:end]:
                    text = text[start + 1:end]
                    break
            self.world.reply_to_user(text or "Yes, I'm here.", kind="answer")

    def on_worker_event(self, event):
        o = self.observed.get(event.worker_id)
        if o is None:
            return  # Only a current physical handle can make an observation.
        o.heard_at = max(o.heard_at, event.time_s)
        if event.kind == "progress":
            o.progress = event.text
        elif event.kind == "need_input":
            o.question = event.question if event.question is not None else event.text
        elif event.kind in ("failed", "stopped", "completed"):
            o.terminal = event.kind
            detail = event.result if event.kind == "completed" else event.error
            o.detail = event.text if detail is None else detail
        self._reconcile(self.world.now())

    def on_clock_tick(self, now_s):
        self._reconcile(now_s)

    def _reconcile(self, now):
        # Negative drift: unwant, exit, or stale observation. Remove all such
        # records before backfilling capacity. A real exit needs no stop call.
        for worker, o in list(self.observed.items()):
            if o.topic not in self.wanted:
                stop = o.terminal is None
            elif o.terminal is not None:
                success = o.terminal == "completed"
                self.receipts[o.topic] = "completed" if success else "failed"
                del self.wanted[o.topic]
                detail = o.detail if success else (o.detail or o.terminal)
                prefix = "Result" if success else "Failure"
                self.world.reply_to_user(f"{prefix} for {o.topic}: {detail}", kind="ack" if success else "alert")
                stop = False
            elif now - o.heard_at >= 120.0:
                self.receipts[o.topic] = "failed"
                del self.wanted[o.topic]
                self.world.reply_to_user(f"No response from {o.topic}; ending this worker.", kind="alert")
                stop = True
            else:
                continue
            del self.observed[worker]
            self.answers.pop(worker, None)
            if stop:
                self.world.stop_worker(worker, graceful=False)

        # Routing a question/answer has no effect on other workers' lifetimes.
        for worker, o in self.observed.items():
            if o.question is None:
                continue
            response = self.answers.pop(worker, None)
            if response is not None and o.question == response[0]:
                o.question = o.published_question = None
                o.heard_at = now
                self.world.send_to_worker(worker, response[1])
            elif o.question != o.published_question:
                o.published_question = o.question
                self.world.reply_to_user(o.question, kind="clarification_request", facts={"topic": o.topic})

        # Positive drift: admit wanted topics not represented in the physical
        # view. The key distinguishes intentional reuse across session batches.
        running = {o.topic for o in self.observed.values()}
        for topic, instruction in self.wanted.items():
            if len(self.observed) >= self.world.max_concurrent_workers:
                break
            if topic not in running:
                worker = self.world.spawn_worker(topic, instruction, key=f"{self.batch}/{topic}")
                self.observed[worker] = _Observation(topic, now)

        if not self.wanted and not self.summarized:
            self.summarized = True
            self.world.reply_to_user("All topics accounted for.", kind="summary", facts=self._snapshot())
