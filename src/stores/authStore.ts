// authStore.ts 基于 Zustand 管理登录态、Token 持久化与注册后一次性默认 API Key。
import { create } from "zustand";

import {
  api,
  getAuthToken,
  setAuthToken,
  setUnauthorizedHandler,
} from "@/lib/api";
import { queryClient } from "@/lib/queryClient";
import { useChatStore } from "@/stores/chatStore";
import { useWorkspaceStore } from "@/stores/workspaceStore";
import type { User } from "@/types/api";

interface AuthState {
  user: User | null;
  loading: boolean;
  bootstrap: () => () => void;
  login: (email: string, password: string) => Promise<void>;
  register: (username: string, email: string, password: string) => Promise<void>;
  logout: () => void;
}

export const useAuthStore = create<AuthState>((set) => ({
  user: null,
  loading: Boolean(getAuthToken()),

  bootstrap() {
    setUnauthorizedHandler(() => useAuthStore.getState().logout());
    const token = getAuthToken();
    if (!token) {
      set({ loading: false });
      return () => setUnauthorizedHandler(null);
    }

    const ctrl = new AbortController();
    api
      .profile(ctrl.signal)
      .then((user) => {
        if (!ctrl.signal.aborted) set({ user });
      })
      .catch((err: unknown) => {
        if ((err as Error).name === "AbortError" || ctrl.signal.aborted) return;
        setAuthToken(null);
        set({ user: null });
      })
      .finally(() => {
        if (!ctrl.signal.aborted) set({ loading: false });
      });

    return () => {
      ctrl.abort();
      setUnauthorizedHandler(null);
    };
  },

  async login(email, password) {
    const resp = await api.login({ email, password });
    setAuthToken(resp.token);
    set({ user: resp.user });
  },

  async register(username, email, password) {
    const resp = await api.register({ username, email, password });
    setAuthToken(resp.token);
    set({ user: resp.user });
  },

  logout() {
    setAuthToken(null);
    useChatStore.getState().reset();
    useWorkspaceStore.getState().closeCanvas();
    queryClient.clear();
    set({ user: null });
  },
}));
