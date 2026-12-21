// useTheme.ts 基于 usehooks-ts 的 useTernaryDarkMode 管理亮/暗/跟随系统主题状态。
import { useTernaryDarkMode, type TernaryDarkMode } from "usehooks-ts";

export type ThemePreference = TernaryDarkMode;

export function useTheme() {
  const { isDarkMode, ternaryDarkMode, setTernaryDarkMode } = useTernaryDarkMode({
    defaultValue: "system",
    localStorageKey: "mentorly_theme",
    initializeWithValue: typeof window !== "undefined",
  });

  return {
    theme: ternaryDarkMode,
    isDark: isDarkMode,
    setTheme: setTernaryDarkMode,
  };
}
