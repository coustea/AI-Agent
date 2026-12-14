import { useCallback, useEffect, useRef, useState } from "react";
import { Loader2 } from "lucide-react";
import { Toaster as SonnerToaster } from "sonner";

import { AuthView } from "@/components/auth/AuthView";
import { ChatHeader } from "@/components/chat/ChatHeader";
import { Composer } from "@/components/chat/Composer";
import { EmptyState } from "@/components/chat/EmptyState";
import { MessageList } from "@/components/chat/MessageList";
import { ConversationSidebar } from "@/components/layout/ConversationSidebar";
import { KnowledgeBaseSheet } from "@/components/knowledge/KnowledgeBaseSheet";
import { LearnerProfileSheet } from "@/components/profile/LearnerProfileSheet";
import { Sheet, SheetContent, SheetTitle } from "@/components/ui/sheet";
import { ArtifactPreviewDialog } from "@/components/workspace/ArtifactPreviewDialog";
import { WorkspacePanel } from "@/components/workspace/WorkspacePanel";
import { AuthProvider, useAuth } from "@/hooks/useAuth";
import { useChat } from "@/hooks/useChat";
import { useTheme } from "@/hooks/useTheme";
import type { PreviewableFile, WorkspaceFile } from "@/types/api";

const TOAST_CLASS_NAMES = {
  toast: "!rounded-xl !border !border-border !bg-card !text-foreground !shadow-md !text-xs",
  description: "!text-muted-foreground",
  closeButton: "!border-border !bg-background !text-foreground hover:!bg-muted",
};

function WorkspaceApp() {
  const { user, logout } = useAuth();
  const { theme, isDark, setTheme } = useTheme();
  const [desktopSidebarOpen, setDesktopSidebarOpen] = useState(true);
  const [desktopWorkspaceOpen, setDesktopWorkspaceOpen] = useState(true);
  const [mobileSidebarOpen, setMobileSidebarOpen] = useState(false);
  const [mobileWorkspaceOpen, setMobileWorkspaceOpen] = useState(false);
  const [isDesktopXl, setIsDesktopXl] = useState(() =>
    typeof window !== "undefined" ? window.matchMedia("(min-width: 1280px)").matches : true,
  );
  const [previewState, setPreviewState] = useState<{
    file: PreviewableFile;
    fromWorkspace: boolean;
  } | null>(null);
  const [profileOpen, setProfileOpen] = useState(false);
  const [knowledgeOpen, setKnowledgeOpen] = useState(false);

  useEffect(() => {
    const mq = window.matchMedia("(min-width: 1280px)");
    const onChange = () => setIsDesktopXl(mq.matches);
    onChange();
    mq.addEventListener("change", onChange);
    return () => mq.removeEventListener("change", onChange);
  }, []);

  const chat = useChat();
  const { activeId, createConversation, retryMessage, clearOutputNewFlag } = chat;
  const activeIdRef = useRef<string | null>(activeId);
  activeIdRef.current = activeId;
  const creatingConvRef = useRef<Promise<string | null> | null>(null);

  const ensureConversationId = useCallback(async () => {
    if (activeIdRef.current) return activeIdRef.current;
    if (creatingConvRef.current) return creatingConvRef.current;
    const pending = createConversation(true)
      .then((created) => created?.id ?? null)
      .finally(() => {
        if (creatingConvRef.current === pending) {
          creatingConvRef.current = null;
        }
      });
    creatingConvRef.current = pending;
    return pending;
  }, [createConversation]);

  const handleToggleWorkspace = () => {
    if (isDesktopXl) {
      setDesktopWorkspaceOpen((v) => !v);
    } else {
      setMobileWorkspaceOpen((v) => !v);
    }
  };

  const handleOpenPreview = (file: WorkspaceFile) => {
    clearOutputNewFlag(file.path);
    setPreviewState({ file, fromWorkspace: true });
  };

  const handleRetryMessage = useCallback(
    (clientId: string) => {
      void retryMessage(clientId);
    },
    [retryMessage],
  );

  const handlePreviewAttachment = useCallback((file: PreviewableFile) => {
    setPreviewState({ file, fromWorkspace: false });
  }, []);

  if (!user) return null;

  const isEmpty = chat.messages.length === 0 && !chat.loadingMessages;

  const renderSidebar = (mobile: boolean) => (
    <ConversationSidebar
      user={user}
      conversations={chat.conversations}
      loading={chat.loadingConversations}
      activeId={chat.activeId}
      theme={theme}
      onSelect={(id) => {
        chat.selectConversation(id);
        setMobileSidebarOpen(false);
      }}
      onCreate={() => {
        void chat.createConversation();
        setMobileSidebarOpen(false);
      }}
      onRename={chat.renameConversation}
      onDelete={(id) => chat.deleteConversation(id)}
      onThemeChange={setTheme}
      onOpenProfile={() => {
        setMobileSidebarOpen(false);
        setProfileOpen(true);
      }}
      onOpenKnowledge={() => {
        setMobileSidebarOpen(false);
        setKnowledgeOpen(true);
      }}
      onLogout={logout}
      onCollapseDesktop={mobile ? undefined : () => setDesktopSidebarOpen(false)}
      onCloseMobile={mobile ? () => setMobileSidebarOpen(false) : undefined}
    />
  );

  const renderWorkspace = (mobile: boolean) => (
    <WorkspacePanel
      hasConversation={Boolean(chat.activeId)}
      files={chat.outputs}
      loading={chat.loadingOutputs}
      error={chat.outputError}
      newPaths={chat.newOutputPaths}
      onRefresh={() => void chat.refreshOutputs()}
      onPreview={handleOpenPreview}
      onCloseMobile={mobile ? () => setMobileWorkspaceOpen(false) : undefined}
    />
  );

  const composerNode = (
    <Composer
      conversationId={chat.activeId}
      blocks={chat.draftBlocks}
      onChangeBlocks={chat.setDraftBlocks}
      onInsertAttachment={chat.insertAttachment}
      streaming={chat.streaming}
      centered={isEmpty}
      enableThinking={chat.enableThinking}
      onToggleThinking={() => chat.setEnableThinking((v) => !v)}
      workspaceCount={chat.outputs.length}
      onOpenWorkspace={handleToggleWorkspace}
      ensureConversationId={ensureConversationId}
      onSend={chat.sendMessage}
      onStop={chat.stopGeneration}
    />
  );

  return (
    <div className="flex h-dvh w-full overflow-hidden bg-background text-foreground">
      <a
        href="#main-content"
        className="sr-only focus:not-sr-only focus:fixed focus:top-2 focus:left-2 focus:z-50 focus:rounded-lg focus:border focus:border-border focus:bg-card focus:px-3 focus:py-1.5 focus:text-xs focus:font-medium focus:text-foreground focus:shadow-md"
      >
        跳到主内容
      </a>
      {desktopSidebarOpen && (
        <div className="hidden w-[264px] shrink-0 border-r border-border/60 lg:block">
          {renderSidebar(false)}
        </div>
      )}

      <Sheet open={mobileSidebarOpen} onOpenChange={setMobileSidebarOpen}>
        <SheetContent side="left" className="w-[280px] p-0">
          <SheetTitle className="sr-only">会话历史</SheetTitle>
          {renderSidebar(true)}
        </SheetContent>
      </Sheet>

      <main id="main-content" className="flex min-w-0 flex-1 flex-col bg-background">
        <ChatHeader
          title={chat.activeConversation?.title || "新会话"}
          hasMessages={!isEmpty}
          streaming={chat.streaming}
          contextTokens={chat.activeConversation?.context_tokens ?? 0}
          contextWindow={chat.activeConversation?.context_window ?? 0}
          contextBreakdown={chat.activeConversation?.context_breakdown ?? null}
          workspaceCount={chat.outputs.length}
          hasNewFiles={chat.newOutputPaths.size > 0}
          sidebarOpen={desktopSidebarOpen}
          workspaceOpen={isDesktopXl ? desktopWorkspaceOpen : mobileWorkspaceOpen}
          isDark={isDark}
          onToggleTheme={() => setTheme(isDark ? "light" : "dark")}
          onOpenMobileSidebar={() => setMobileSidebarOpen(true)}
          onOpenDesktopSidebar={() => setDesktopSidebarOpen(true)}
          onCreateConversation={() => {
            void chat.createConversation();
          }}
          onToggleWorkspace={handleToggleWorkspace}
        />

        {isEmpty ? (
          <div className="min-h-0 flex-1 overflow-y-auto">
            <EmptyState
              username={user.username}
              onPickPrompt={(text) => chat.setDraftText(text)}
              composer={composerNode}
            />
          </div>
        ) : (
          <>
            <MessageList
              messages={chat.messages}
              loading={chat.loadingMessages}
              streaming={chat.streaming}
              onRetry={handleRetryMessage}
              onPreviewAttachment={handlePreviewAttachment}
            />
            {composerNode}
          </>
        )}
      </main>

      {desktopWorkspaceOpen && (
        <div className="hidden w-[328px] shrink-0 border-l border-border/60 xl:block">
          {renderWorkspace(false)}
        </div>
      )}

      <Sheet open={mobileWorkspaceOpen} onOpenChange={setMobileWorkspaceOpen}>
        <SheetContent side="right" className="w-[340px] p-0 sm:max-w-[360px]">
          <SheetTitle className="sr-only">工作区产物</SheetTitle>
          {renderWorkspace(true)}
        </SheetContent>
      </Sheet>

      <ArtifactPreviewDialog
        file={previewState?.file ?? null}
        files={previewState?.fromWorkspace ? chat.outputs : undefined}
        onSelectFile={(next) => {
          if (next.path) chat.clearOutputNewFlag(next.path);
          setPreviewState({ file: next, fromWorkspace: true });
        }}
        onClose={() => setPreviewState(null)}
      />
      <LearnerProfileSheet open={profileOpen} onOpenChange={setProfileOpen} />
      <KnowledgeBaseSheet open={knowledgeOpen} onOpenChange={setKnowledgeOpen} />
    </div>
  );
}

function RootRouter() {
  const { user, loading } = useAuth();

  if (loading) {
    return (
      <div className="flex min-h-dvh items-center justify-center gap-2 bg-background text-xs text-muted-foreground">
        <Loader2 className="size-4 animate-spin" aria-hidden="true" />
        <span>正在校验登录状态…</span>
      </div>
    );
  }

  return user ? <WorkspaceApp /> : <AuthView />;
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
