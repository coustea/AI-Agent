import { lazy, Suspense } from "react";
import { Loader2 } from "lucide-react";
import { Toaster as SonnerToaster } from "sonner";

import { AuthView } from "@/components/auth/AuthView";
import { AuthProvider, useAuth } from "@/hooks/useAuth";

// 登录后再按需加载完整研习工作台，使登录首屏免于下载 Markdown、KaTeX 与会话编排脚本。
const WorkspaceShell = lazy(() => import("@/components/layout/WorkspaceShell"));

const TOAST_CLASS_NAMES = {
  toast: "!rounded-xl !border !border-border !bg-card !text-foreground !shadow-md !text-xs",
  description: "!text-muted-foreground",
  closeButton: "!border-border !bg-background !text-foreground hover:!bg-muted",
};

function FullPageLoader({ text }: { text: string }) {
  return (
    <div className="flex min-h-dvh items-center justify-center gap-2 bg-background text-xs text-muted-foreground">
      <Loader2 className="size-4 animate-spin text-accent" aria-hidden="true" />
      <span>{text}</span>
    </div>
  );
}

function RootRouter() {
  const { user, loading } = useAuth();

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
    <AuthProvider>
      <RootRouter />
      <SonnerToaster
        position="top-center"
        offset={56}
        closeButton
        toastOptions={{ classNames: TOAST_CLASS_NAMES }}
      />
    </AuthProvider>
  );
}
