import { useEffect, useState } from "react";

const changed = "gramly:navigation";
type LeaveGuard = (go: () => void) => void;
let guard: LeaveGuard | null = null;
let index = Number(history.state?.gramlyIndex) || 0;
let restoring: number | null = null;
let accepted = false;
history.replaceState({ ...history.state, gramlyIndex: index }, "");
export function setNavigationGuard(value: LeaveGuard | null) { guard = value; }
function publish() {
  index = Number(history.state?.gramlyIndex) || 0;
  window.dispatchEvent(new Event(changed));
}
export function updateUrl(values: Record<string, string | number | null>, replace = false) {
  const url = new URL(location.href);
  Object.entries(values).forEach(([key, value]) => value === null || value === "" ? url.searchParams.delete(key) : url.searchParams.set(key, String(value)));
  if (url.href === location.href) return;
  history[replace ? "replaceState" : "pushState"]({ ...history.state, gramlyIndex: index + (replace ? 0 : 1) }, "", url);
  publish();
}
window.addEventListener("popstate", event => {
  if (restoring !== null) {
    const delta = restoring;
    restoring = null;
    const go = () => { accepted = true; history.go(delta); };
    guard ? guard(go) : go();
    return;
  }
  if (accepted) { accepted = false; publish(); return; }
  const target = event.state?.gramlyIndex;
  if (guard && typeof target === "number" && target !== index) {
    // Restore the existing entry while asking; cancellation must not rewrite history.
    restoring = target - index;
    history.go(-restoring);
  } else publish();
});
export function useUrlState<T extends string | number>(key: string, fallback: T): [T, (value: T | ((old: T) => T)) => void] {
  const read = (): T => {
    const raw = new URL(location.href).searchParams.get(key);
    if (typeof fallback === "number") return (raw && /^\d+$/.test(raw) && Number(raw) > 0 ? Number(raw) : fallback) as T;
    return (raw ?? fallback) as T;
  };
  const [value, setValue] = useState(read);
  useEffect(() => {
    const sync = () => setValue(read());
    sync();
    window.addEventListener(changed, sync);
    return () => window.removeEventListener(changed, sync);
  }, [key, fallback]);
  return [value, next => updateUrl({ [key]: typeof next === "function" ? next(value) : next })];
}
