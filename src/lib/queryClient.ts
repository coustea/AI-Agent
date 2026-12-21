// queryClient.ts 提供全局共享的 TanStack Query 客户端实例，统一管理重试、窗口焦点策略与登出清空。
import { QueryClient } from "@tanstack/react-query";

export const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      retry: false,
      refetchOnWindowFocus: false,
      staleTime: 30_000,
    },
  },
});
