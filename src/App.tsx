// App.tsx 挂载全局查询缓存、主题同步、提示气泡与认证路由。
import { lazy, Suspense, useEffect } from "react";
import { QueryClientProvider } from "@tanstack/react-query";
import { Loader2 } from "lucide-react";
import { Toaster as SonnerToaster } from "sonner";

import { AuthView } from "@/components/auth/AuthView";
import { TooltipProvider } from "@/components/ui/tooltip";
import { useTheme } from "@/hooks/useTheme";
import { queryClient } from "@/lib/queryClient";
import { useAuthStore } from "@/stores/authStore";

// 登录后再按需加载完整研习工作台，使登录首屏免于下载 Markdown、KaTeX 与会话编排脚本。
const WorkspaceShell = lazy(() => import("@/components/layout/WorkspaceShell"));

const TOAST_CLASS_NAMES = {
  toast: "!rounded-xl !border-0 !bg-card !text-foreground !shadow-floating !ring-1 !ring-foreground/[0.07] dark:!ring-white/[0.09] !text-xs",
  description: "!text-muted-foreground",
  closeButton: "!border-0 !bg-secondary !text-foreground hover:!bg-muted",
};

function FullPageLoader({ text }: { text: string }) {
  return (
    <div className="flex min-h-dvh items-center justify-center gap-2 bg-background text-xs text-muted-foreground">
      <Loader2 className="size-4 animate-spin text-primary" aria-hidden="true" />
      <span>{text}</span>
    </div>
  );
}

/** 将 usehooks-ts 的暗亮主题状态同步到 html.dark 类名。 */
function ThemeSync() {
  const { isDark } = useTheme();
  useEffect(() => {
    document.documentElement.classList.toggle("dark", isDark);
  }, [isDark]);
  return null;
}

function RootRouter() {
  const user = useAuthStore((s) => s.user);
  const loading = useAuthStore((s) => s.loading);
  const bootstrap = useAuthStore((s) => s.bootstrap);

  useEffect(() => bootstrap(), [bootstrap]);

  if (loading) {
    return <FullPageLoader text="正在校验登录状态…" />;
  }

  if (!user) {
    return <AuthView />;
  }

  return (
    <Suspense fallback={<FullPageLoader text="正在加载研习工作台…" />}>
      <WorkspaceShell />
    </Suspense>
  );
}

export default function App() {
  return (
    <QueryClientProvider client={queryClient}>
      <ThemeSync />
      <TooltipProvider delayDuration={300}>
        <RootRouter />
        <SonnerToaster
          position="top-center"
          offset={56}
          closeButton
          toastOptions={{ classNames: TOAST_CLASS_NAMES }}
        />
      </TooltipProvider>
    </QueryClientProvider>
  );
}
