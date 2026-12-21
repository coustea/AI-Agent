// workspaceStore.ts 基于 Zustand + persist 管理用户可选画布模式偏好与 HTML 图解展开状态。
import { create } from "zustand";
import { createJSONStorage, persist, type StateStorage } from "zustand/middleware";

import type { HtmlCanvasTheme } from "@/lib/htmlDiagram";

const NOOP_STORAGE: StateStorage = {
  getItem: () => null,
  setItem: () => undefined,
  removeItem: () => undefined,
};

/** 返回浏览器可用 localStorage；在 SSR 或受限存储环境下优雅退回空存储。 */
export function safeLocalStorage(): StateStorage {
  try {
    if (typeof window !== "undefined" && typeof window.localStorage?.getItem === "function") {
      return window.localStorage;
    }
  } catch {
    // 忽略隐私模式下访问 localStorage 抛出的 SecurityError
  }
  return NOOP_STORAGE;
}

export interface CanvasArtifact {
  title: string;
  code: string;
  initialTheme?: HtmlCanvasTheme;
}

export type CanvasPresentation = "centered" | "sidecar";

interface WorkspaceUiState {
  /** 用户是否主动开启画布模式（默认关闭；关闭时图解直接居中展开）。 */
  canvasEnabled: boolean;
  canvasArtifact: CanvasArtifact | null;
  canvasPresentation: CanvasPresentation;
  toggleCanvasMode: () => void;
  openHtmlArtifact: (artifact: CanvasArtifact) => void;
  setCanvasPresentation: (presentation: CanvasPresentation) => void;
  closeCanvas: () => void;
}

export const useWorkspaceStore = create<WorkspaceUiState>()(
  persist(
    (set, get) => ({
      canvasEnabled: false,
      canvasArtifact: null,
      canvasPresentation: "centered",

      toggleCanvasMode() {
        const next = !get().canvasEnabled;
        set(
          next
            ? { canvasEnabled: true }
            : { canvasEnabled: false, canvasArtifact: null, canvasPresentation: "centered" },
        );
      },

      openHtmlArtifact(artifact) {
        set({
          canvasArtifact: artifact,
          canvasPresentation: get().canvasEnabled ? "sidecar" : "centered",
        });
      },

      setCanvasPresentation(canvasPresentation) {
        set({ canvasPresentation });
      },

      closeCanvas() {
        set({ canvasArtifact: null, canvasPresentation: "centered" });
      },
    }),
    {
      name: "mentorly_workspace_ui",
      storage: createJSONStorage(safeLocalStorage),
      partialize: (state) => ({ canvasEnabled: state.canvasEnabled }),
    },
  ),
);
