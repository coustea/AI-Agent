import { useCallback, useEffect, useRef, useState } from "react";

import { api } from "@/lib/api";
import type { WorkspaceFile } from "@/types/api";

export function useWorkspace(conversationId: string | null, refreshToken = 0) {
  const [files, setFiles] = useState<WorkspaceFile[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [newPaths, setNewPaths] = useState<Set<string>>(new Set());
  const prevPathsRef = useRef<Set<string>>(new Set());
  const prevConvIdRef = useRef<string | null>(null);
  const abortRef = useRef<AbortController | null>(null);

  const refresh = useCallback(
    async (highlightNew = false) => {
      if (!conversationId) {
        setFiles([]);
        setError(null);
        setNewPaths(new Set());
        prevPathsRef.current = new Set();
        return;
      }

      abortRef.current?.abort();
      const ctrl = new AbortController();
      abortRef.current = ctrl;

      setLoading(true);
      setError(null);
      try {
        const rows = (await api.listWorkspaceFiles(conversationId, ctrl.signal)) ?? [];
        if (ctrl.signal.aborted) return;
        if (highlightNew) {
          const added = new Set<string>();
          for (const f of rows) {
            if (!prevPathsRef.current.has(f.path)) added.add(f.path);
          }
          if (added.size > 0) setNewPaths(added);
        } else {
          setNewPaths(new Set());
        }
        prevPathsRef.current = new Set(rows.map((f) => f.path));
        setFiles(rows);
      } catch (err) {
        if ((err as Error).name === "AbortError") return;
        setError(err instanceof Error ? err.message : "加载工作区文件失败");
      } finally {
        if (abortRef.current === ctrl) {
          setLoading(false);
        }
      }
    },
    [conversationId],
  );

  useEffect(() => {
    const isSameConversation = prevConvIdRef.current === conversationId;
    prevConvIdRef.current = conversationId;
    void refresh(isSameConversation && refreshToken > 0);
    return () => abortRef.current?.abort();
  }, [conversationId, refreshToken, refresh]);

  const clearNewFlag = useCallback((path: string) => {
    setNewPaths((prev) => {
      if (!prev.has(path)) return prev;
      const next = new Set(prev);
      next.delete(path);
      return next;
    });
  }, []);

  return { files, loading, error, newPaths, refresh, clearNewFlag };
}
