/** In-memory bridge for independently mounted runner roots. App owns identity and balance. */
export interface StudioBalance {
  readonly actorId: number;
  readonly credits: number;
  readonly language: string;
  readonly open: boolean;
  readonly showHeader?: boolean;
  readonly onOpen: () => void;
}

// Checkout identity also applies to the standard skin (without a balance sheet).
let actor: number | null = null;
const actorListeners = new Set<() => void>();
export const readStudioActor = () => actor;
export function subscribeStudioActor(listener: () => void) {
  actorListeners.add(listener);
  return () => { actorListeners.delete(listener); };
}
export function publishStudioActor(id: number | null) {
  if (actor === id) return;
  actor = id;
  actorListeners.forEach(listener => listener());
}

let snapshot: StudioBalance | null = null;
const listeners = new Set<() => void>();
export const readStudioBalance = () => snapshot;
export function subscribeStudioBalance(listener: () => void) {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}
export function publishStudioBalance(value: StudioBalance | null) {
  const published: StudioBalance | null = value ? Object.freeze({ ...value,
    onOpen: () => { if (snapshot === published) value.onOpen(); },
  }) : null;
  snapshot = published;
  listeners.forEach(listener => listener());
}

/** Open the existing payment form only for the current authenticated viewer. */
export function openStudioBalance(actorId: number): boolean {
  const current = readStudioBalance();
  if (!current || current.actorId !== actorId || readStudioActor() !== actorId) return false;
  if (!current.open) current.onOpen();
  return true;
}

/** The standard skin also has a balance bridge, but a studio downgrade still revokes open studio forms. */
export function studioBalanceRevoked(previous: StudioBalance | null, current: StudioBalance | null): boolean {
  return Boolean(previous && (!current || previous.actorId !== current.actorId
    || (previous.showHeader === true && current.showHeader === false)));
}
