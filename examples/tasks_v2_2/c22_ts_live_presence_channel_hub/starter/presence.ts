export type Identity = { user_id: string; session_id: string };
export type Member = Identity & { epoch: string; expires_at_ms: number; ttl: number };
export type Event = Identity & { seq: number; client_msg_id: string; body: string };
export type Room = { members: Member[]; events: Event[] };

export class HubError extends Error {
  code: string;
  constructor(code: string, message = code) {
    super(message);
    this.code = code;
  }
}

function matches(member: Identity, identity: Identity) {
  return member.user_id === identity.user_id && member.session_id === identity.session_id;
}

export function join(room: Room, identity: Identity, now: number, ttl: number): Member {
  const old = room.members.find(m => matches(m, identity));
  const member = { ...identity, epoch: old?.epoch ?? '1', expires_at_ms: now + ttl, ttl };
  room.members = room.members.filter(m => !matches(m, identity));
  room.members.push(member);
  return member;
}

export function liveMember(room: Room, identity: Identity, now: number): Member {
  const member = room.members.find(m => matches(m, identity));
  if (!member || member.expires_at_ms <= now) throw new HubError('LEASE_INACTIVE');
  return member;
}

export function leave(room: Room, identity: Identity) {
  room.members = room.members.filter(m => !matches(m, identity));
}

export function members(room: Room, now: number) {
  return room.members.filter(m => m.expires_at_ms > now).map(memberView);
}

export function memberView({ ttl: _ttl, ...member }: Member) {
  return member;
}

export function sweep(room: Room, now: number) {
  const before = room.members.length;
  room.members = room.members.filter(m => m.expires_at_ms > now);
  return before - room.members.length;
}

export function publish(room: Room, identity: Identity, client_msg_id: string, body: string): Event {
  const event = { ...identity, seq: room.events.length + 1, client_msg_id, body };
  room.events.push(event);
  return event;
}
