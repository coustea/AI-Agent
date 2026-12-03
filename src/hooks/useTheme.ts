import { useEffect, useSyncExternalStore } from "react";

export type ThemePreference = "system" | "light" | "dark";

const STORAGE_KEY = "color-scheme";
const DARK_MQ = "(prefers-color-scheme: dark)";

let cachedPref: ThemePreference | null = null;
const listeners = new Set<() => void>();
let listening = false;

function readPreference(): ThemePreference {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    if (raw === "light" || raw === "dark") return raw;
  } catch {
    // 忽略受限存储环境
  }
  return "system";
}

function getPreference(): ThemePreference {
  if (cachedPref === null) {
    cachedPref = typeof window !== "undefined" ? readPreference() : "system";
  }
  return cachedPref;
}

function resolveDark(pref: ThemePreference): boolean {
  if (pref === "dark") return true;
  if (pref === "light") return false;
  return typeof window !== "undefined" && window.matchMedia(DARK_MQ).matches;
}

function applyPreference(pref: ThemePreference): void {
  if (typeof document === "undefined") return;
  document.documentElement.classList.toggle("dark", resolveDark(pref));
}

function notify(): void {
  for (const listener of listeners) listener();
}

function ensureExternalListeners(): void {
  if (listening || typeof window === "undefined") return;
  listening = true;
  const mq = window.matchMedia(DARK_MQ);
  const sync = () => {
    cachedPref = readPreference();
    applyPreference(cachedPref);
    notify();
  };
  mq.addEventListener("change", sync);
  window.addEventListener("storage", (e) => {
    if (e.key === STORAGE_KEY || e.key === null) sync();
  });
}

function subscribe(listener: () => void): () => void {
  ensureExternalListeners();
  listeners.add(listener);
  return () => listeners.delete(listener);
}

function getDarkSnapshot(): boolean {
  return resolveDark(getPreference());
}

function setThemePreference(next: ThemePreference): void {
  try {
    if (next === "system") {
      localStorage.removeItem(STORAGE_KEY);
    } else {
      localStorage.setItem(STORAGE_KEY, next);
    }
  } catch {
    // 即使无法持久化也立即应用到当前页
  }
  cachedPref = next;
  applyPreference(next);
  notify();
}

export function useTheme() {
  const theme = useSyncExternalStore(subscribe, getPreference, () => "system" as ThemePreference);
  const isDark = useSyncExternalStore(subscribe, getDarkSnapshot, () => false);

  useEffect(() => {
    applyPreference(theme);
  }, [theme]);

  return { theme, isDark, setTheme: setThemePreference };
}

/** 订阅当前明暗主题状态，供第三方预览库及图表组件同步。 */
export function useDocumentDarkMode(): boolean {
  return useSyncExternalStore(subscribe, getDarkSnapshot, () => false);
}
