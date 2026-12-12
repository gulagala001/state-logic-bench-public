import { randomUUID } from 'node:crypto';

export class HubError extends Error {
  readonly code: string;
  constructor(code: string, message: string) {
    super(message);
    this.code = code;
  }
}

type Session = { user_id: string; session_id: string };
type Member = Session & { epoch: string; ttl: number; expiry: string };
type Event = Session & { seq: number; client_msg_id: string; body: string };
export type ChannelState = { channel: string; members: Member[]; events: Event[] };

type Fence = Session & { epoch: string };
export type Command =
  | { kind: 'join'; session: Session; ttl: number }
  | { kind: 'heartbeat' | 'leave'; session: Fence }
  | { kind: 'publish'; session: Fence; id: string; body: string }
  | { kind: 'presence' | 'sweep' }
  | { kind: 'resume'; cursor: number };

function sameSession(member: Session, session: Session): boolean {
  return member.user_id === session.user_id && member.session_id === session.session_id;
}

function isLive(member: Member, now: bigint): boolean {
  return now < BigInt(member.expiry);
}

function view({ user_id, session_id, epoch, expiry }: Member) {
  // Both inputs are safe integers, but their sum need not fit in a JS number.
  // Keep the exact expiry on disk and emit an exact JSON integer on the wire.
  const expires_at_ms = Number.isSafeInteger(Number(expiry)) ? Number(expiry) : JSON.rawJSON(expiry);
  return { user_id, session_id, epoch, expires_at_ms };
}

function requireLive(room: ChannelState, fence: Fence, now: bigint): number {
  const index = room.members.findIndex(member => sameSession(member, fence));
  const member = room.members[index];
  if (!member || member.epoch !== fence.epoch || !isLive(member, now)) {
    throw new HubError('LEASE_INACTIVE', 'Join to obtain a current, live epoch for this session.');
  }
  return index;
}

export function run(room: ChannelState, command: Command, nowMs: number) {
  const now = BigInt(nowMs);
  switch (command.kind) {
    case 'join': {
      const member = {
        ...command.session, epoch: randomUUID(), ttl: command.ttl,
        expiry: String(now + BigInt(command.ttl)),
      };
      const index = room.members.findIndex(old => sameSession(old, member));
      if (index < 0) room.members.push(member);
      else room.members[index] = member;
      return view(member);
    }
    case 'heartbeat': {
      const member = room.members[requireLive(room, command.session, now)];
      const extension = now + BigInt(member.ttl);
      if (extension > BigInt(member.expiry)) member.expiry = String(extension);
      return view(member);
    }
    case 'leave': {
      const index = requireLive(room, command.session, now);
      const [{ user_id, session_id }] = room.members.splice(index, 1);
      return { user_id, session_id, left: true };
    }
    case 'publish': {
      requireLive(room, command.session, now);
      const { user_id, session_id } = command.session;
      const client_msg_id = command.id;
      const duplicate = room.events.find(event => event.user_id === user_id && event.client_msg_id === client_msg_id);
      if (duplicate) {
        if (duplicate.body !== command.body) {
          throw new HubError('MSG_ID_CONFLICT', 'This message ID already names different text in this channel.');
        }
        return { seq: duplicate.seq, client_msg_id };
      }
      const seq = room.events.length + 1;
      room.events.push({ seq, user_id, session_id, client_msg_id, body: command.body });
      return { seq, client_msg_id };
    }
    case 'presence':
      return { members: room.members.filter(member => isLive(member, now)).map(view) };
    case 'sweep': {
      const size = room.members.length;
      room.members = room.members.filter(member => isLive(member, now));
      return { removed: size - room.members.length };
    }
    case 'resume':
      // Sequence n is at index n - 1. The next index starts strictly after n.
      return { events: room.events.slice(command.cursor) };
  }
}
