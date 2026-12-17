import { lazy, Suspense, useCallback, useEffect, useState } from "react";

import { ChatHeader } from "@/components/chat/ChatHeader";
import { Composer } from "@/components/chat/Composer";
import { EmptyState } from "@/components/chat/EmptyState";
import { MessageList } from "@/components/chat/MessageList";
import { ConversationSidebar } from "@/components/layout/ConversationSidebar";
import { Sheet, SheetContent, SheetTitle } from "@/components/ui/sheet";
import { WorkspacePanel } from "@/components/workspace/WorkspacePanel";
import { useAuth } from "@/hooks/useAuth";
import { useChat } from "@/hooks/useChat";
import { useModelSelection } from "@/hooks/useModelSelection";
import { useTheme } from "@/hooks/useTheme";
import type { ModelOption, PreviewableFile, WorkspaceFile } from "@/types/api";

// 非首屏重型弹层与抽屉按需懒加载，仅在用户实际打开时拉取对应分包。
const ArtifactPreviewDialog = lazy(() =>
  import("@/components/workspace/ArtifactPreviewDialog").then((m) => ({
    default: m.ArtifactPreviewDialog,
  })),
);
const LearnerProfileSheet = lazy(() =>
  import("@/components/profile/LearnerProfileSheet").then((m) => ({
    default: m.LearnerProfileSheet,
  })),
);
const KnowledgeBaseSheet = lazy(() =>
  import("@/components/knowledge/KnowledgeBaseSheet").then((m) => ({
    default: m.KnowledgeBaseSheet,
  })),
);

export default function WorkspaceShell() {
  const { user, logout } = useAuth();
  const { theme, isDark, setTheme } = useTheme();
  const [desktopSidebarOpen, setDesktopSidebarOpen] = useState(true);
  const [desktopWorkspaceOpen, setDesktopWorkspaceOpen] = useState(false);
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
    mq.addEventListener("change", onChange);
    return () => mq.removeEventListener("change", onChange);
  }, []);

  const chat = useChat();
  const {
    createConversation,
    ensureConversationId,
    selectConversation,
    clearOutputNewFlag,
    refreshOutputs,
    setEnableThinking,
    setDraftText,
  } = chat;
  const handleModelApplied = useCallback(
    (model: ModelOption) => {
      chat.applyContextWindow(model.context_window);
    },
    [chat.applyContextWindow],
  );
  const modelSelection = useModelSelection(handleModelApplied);

  const handleToggleWorkspace = useCallback(() => {
    if (isDesktopXl) {
      setDesktopWorkspaceOpen((v) => !v);
    } else {
      setMobileWorkspaceOpen((v) => !v);
    }
  }, [isDesktopXl]);

  const handleOpenPreview = useCallback(
    (file: WorkspaceFile) => {
      clearOutputNewFlag(file.path);
      setPreviewState({ file, fromWorkspace: true });
    },
    [clearOutputNewFlag],
  );

  const handlePreviewAttachment = useCallback((file: PreviewableFile) => {
    setPreviewState({ file, fromWorkspace: false });
  }, []);

  const handleSelectConversation = useCallback(
    (id: string) => {
      selectConversation(id);
      setMobileSidebarOpen(false);
    },
    [selectConversation],
  );

  const handleCreateConversation = useCallback(() => {
    void createConversation();
    setMobileSidebarOpen(false);
  }, [createConversation]);

  const handleOpenProfile = useCallback(() => {
    setMobileSidebarOpen(false);
    setProfileOpen(true);
  }, []);

  const handleOpenKnowledge = useCallback(() => {
    setMobileSidebarOpen(false);
    setKnowledgeOpen(true);
  }, []);

  const handleCollapseDesktopSidebar = useCallback(() => setDesktopSidebarOpen(false), []);
  const handleCollapseDesktopWorkspace = useCallback(() => setDesktopWorkspaceOpen(false), []);
  const handleCloseMobileSidebar = useCallback(() => setMobileSidebarOpen(false), []);
  const handleOpenMobileSidebar = useCallback(() => setMobileSidebarOpen(true), []);
  const handleOpenDesktopSidebar = useCallback(() => setDesktopSidebarOpen(true), []);
  const handleCloseMobileWorkspace = useCallback(() => setMobileWorkspaceOpen(false), []);
  const handleRefreshOutputs = useCallback(() => {
    void refreshOutputs();
  }, [refreshOutputs]);
  const handleToggleThinking = useCallback(() => {
    setEnableThinking((v) => !v);
  }, [setEnableThinking]);
  const handleToggleTheme = useCallback(() => {
    setTheme(isDark ? "light" : "dark");
  }, [isDark, setTheme]);
  const handleInsertKnowledgeSnippet = useCallback(
    (text: string) => {
      setDraftText(text);
      setKnowledgeOpen(false);
    },
    [setDraftText],
  );
  const handleSelectPreviewFile = useCallback(
    (next: PreviewableFile) => {
      if (next.path) clearOutputNewFlag(next.path);
      setPreviewState({ file: next, fromWorkspace: true });
    },
    [clearOutputNewFlag],
  );
  const handleClosePreview = useCallback(() => setPreviewState(null), []);

  const isEmpty = chat.messages.length === 0 && !chat.loadingMessages;

  if (!user) return null;

  const composerNode = (
    <Composer
      conversationId={chat.activeId}
      blocks={chat.draftBlocks}
      onChangeBlocks={chat.setDraftBlocks}
      onInsertAttachment={chat.insertAttachment}
      streaming={chat.streaming}
      compacting={chat.compacting}
      centered={isEmpty}
      enableThinking={chat.enableThinking}
      onToggleThinking={handleToggleThinking}
      ensureConversationId={ensureConversationId}
      onSend={chat.sendMessage}
      onStop={chat.stopGeneration}
    />
  );

  const sharedSidebarProps = {
    user,
    conversations: chat.conversations,
    loading: chat.loadingConversations,
    activeId: chat.activeId,
    theme,
    onSelect: handleSelectConversation,
    onCreate: handleCreateConversation,
    onRename: chat.renameConversation,
    onDelete: chat.deleteConversation,
    onThemeChange: setTheme,
    onOpenProfile: handleOpenProfile,
    onOpenKnowledge: handleOpenKnowledge,
    onLogout: logout,
  };

  const sharedWorkspaceProps = {
    hasConversation: Boolean(chat.activeId),
    files: chat.outputs,
    loading: chat.loadingOutputs,
    error: chat.outputError,
    newPaths: chat.newOutputPaths,
    onRefresh: handleRefreshOutputs,
    onPreview: handleOpenPreview,
  };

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
          <ConversationSidebar
            {...sharedSidebarProps}
            onCollapseDesktop={handleCollapseDesktopSidebar}
          />
        </div>
      )}

      <Sheet open={mobileSidebarOpen} onOpenChange={setMobileSidebarOpen}>
        <SheetContent side="left" className="w-[280px] p-0">
          <SheetTitle className="sr-only">会话历史</SheetTitle>
          <ConversationSidebar
            {...sharedSidebarProps}
            onCloseMobile={handleCloseMobileSidebar}
          />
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
          modelName={modelSelection.currentOption?.model ?? modelSelection.currentModel}
          modelProvider={modelSelection.currentOption?.provider ?? ""}
          modelCount={modelSelection.models.length}
          modelLoading={modelSelection.loading}
          modelSwitching={modelSelection.switching}
          modelError={modelSelection.error}
          sidebarOpen={desktopSidebarOpen}
          workspaceOpen={isDesktopXl ? desktopWorkspaceOpen : mobileWorkspaceOpen}
          isDark={isDark}
          onToggleTheme={handleToggleTheme}
          onOpenMobileSidebar={handleOpenMobileSidebar}
          onOpenDesktopSidebar={handleOpenDesktopSidebar}
          onCreateConversation={handleCreateConversation}
          onToggleWorkspace={handleToggleWorkspace}
          onRandomModel={modelSelection.switchRandomModel}
          onReloadModels={modelSelection.reload}
        />

        {isEmpty ? (
          <div className="min-h-0 flex-1 overflow-y-auto thin-scrollbar">
            <EmptyState
              username={user.username}
              onPickPrompt={setDraftText}
              onOpenKnowledge={handleOpenKnowledge}
              onOpenProfile={handleOpenProfile}
              composer={composerNode}
            />
          </div>
        ) : (
          <>
            <MessageList
              messages={chat.messages}
              loading={chat.loadingMessages}
              streaming={chat.streaming}
              onRetry={chat.retryMessage}
              onPreviewAttachment={handlePreviewAttachment}
            />
            {composerNode}
          </>
        )}
      </main>

      {desktopWorkspaceOpen && (
        <div className="hidden w-[328px] shrink-0 border-l border-border/60 xl:block">
          <WorkspacePanel
            {...sharedWorkspaceProps}
            onCollapseDesktop={handleCollapseDesktopWorkspace}
          />
        </div>
      )}

      <Sheet open={mobileWorkspaceOpen} onOpenChange={setMobileWorkspaceOpen}>
        <SheetContent side="right" className="w-[340px] p-0 sm:max-w-[360px]">
          <SheetTitle className="sr-only">工作区产物</SheetTitle>
          <WorkspacePanel
            {...sharedWorkspaceProps}
            onCloseMobile={handleCloseMobileWorkspace}
          />
        </SheetContent>
      </Sheet>

      {previewState && (
        <Suspense fallback={null}>
          <ArtifactPreviewDialog
            file={previewState.file}
            files={previewState.fromWorkspace ? chat.outputs : undefined}
            onSelectFile={handleSelectPreviewFile}
            onClose={handleClosePreview}
          />
        </Suspense>
      )}

      {profileOpen && (
        <Suspense fallback={null}>
          <LearnerProfileSheet open={profileOpen} onOpenChange={setProfileOpen} />
        </Suspense>
      )}

      {knowledgeOpen && (
        <Suspense fallback={null}>
          <KnowledgeBaseSheet
            open={knowledgeOpen}
            onOpenChange={setKnowledgeOpen}
            onInsertSnippet={handleInsertKnowledgeSnippet}
          />
        </Suspense>
      )}
    </div>
  );
}
