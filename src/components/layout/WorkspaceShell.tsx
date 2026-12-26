// WorkspaceShell.tsx 组装 Claude 风格学习工作台布局，统一承接画布分屏、居中展开与各类抽屉弹窗。
import { lazy, Suspense, useCallback, useEffect, useState } from "react";
import { useMediaQuery } from "usehooks-ts";

import { ChatHeader } from "@/components/chat/ChatHeader";
import { Composer } from "@/components/chat/Composer";
import { EmptyState } from "@/components/chat/EmptyState";
import { HtmlCanvasPanel } from "@/components/chat/HtmlCanvasPanel";
import { MessageList } from "@/components/chat/MessageList";
import { ConversationSidebar } from "@/components/layout/ConversationSidebar";
import { Dialog, DialogContent, DialogTitle } from "@/components/ui/dialog";
import {
  ResizableHandle,
  ResizablePanel,
  ResizablePanelGroup,
} from "@/components/ui/resizable";
import { Sheet, SheetContent, SheetTitle } from "@/components/ui/sheet";
import { WorkspacePanel } from "@/components/workspace/WorkspacePanel";
import { EMPTY_SESSION, getDraftSession } from "@/lib/chatSession";
import { useAuthStore } from "@/stores/authStore";
import { useChatStore } from "@/stores/chatStore";
import { useWorkspaceStore } from "@/stores/workspaceStore";
import type { PreviewableFile, WorkspaceFile } from "@/types/api";

const ArtifactPreviewDialog = lazy(() =>
  import("@/components/workspace/ArtifactPreviewDialog").then((m) => ({
    default: m.ArtifactPreviewDialog,
  })),
);
const LearnerProfileDialog = lazy(() =>
  import("@/components/profile/LearnerProfileDialog").then((m) => ({
    default: m.LearnerProfileDialog,
  })),
);
const KnowledgeBaseSheet = lazy(() =>
  import("@/components/knowledge/KnowledgeBaseSheet").then((m) => ({
    default: m.KnowledgeBaseSheet,
  })),
);
const ApiKeySecretDialog = lazy(() =>
  import("@/components/api-keys/ApiKeySecretDialog").then((m) => ({
    default: m.ApiKeySecretDialog,
  })),
);

export default function WorkspaceShell() {
  const user = useAuthStore((s) => s.user);
  const logout = useAuthStore((s) => s.logout);
  const registrationApiKey = useAuthStore((s) => s.registrationApiKey);
  const dismissRegistrationApiKey = useAuthStore((s) => s.dismissRegistrationApiKey);

  const conversations = useChatStore((s) => s.conversations);
  const loadingConversations = useChatStore((s) => s.loadingConversations);
  const activeId = useChatStore((s) => s.activeId);
  // 只选择当前会话与队列中的草稿分片，背景会话更新不会重渲染整个工作台。
  const activeSession = useChatStore((s) =>
    s.activeId ? (s.sessions[s.activeId] ?? EMPTY_SESSION) : EMPTY_SESSION,
  );
  const draftBlocks = useChatStore((s) => getDraftSession(s.sessions, s.activeId).draftBlocks);
  const enableThinking = useChatStore((s) => s.enableThinking);
  const reasoningEffort = useChatStore((s) => s.reasoningEffort);
  const initChat = useChatStore((s) => s.init);
  const selectChatConversation = useChatStore((s) => s.selectConversation);
  const createChatConversation = useChatStore((s) => s.createConversation);
  const renameConversation = useChatStore((s) => s.renameConversation);
  const deleteConversation = useChatStore((s) => s.deleteConversation);
  const refreshOutputs = useChatStore((s) => s.refreshOutputs);
  const clearOutputNewFlag = useChatStore((s) => s.clearOutputNewFlag);
  const sendMessage = useChatStore((s) => s.sendMessage);
  const retryMessage = useChatStore((s) => s.retryMessage);
  const stopGeneration = useChatStore((s) => s.stopGeneration);
  const setDraftBlocks = useChatStore((s) => s.setDraftBlocks);
  const setDraftText = useChatStore((s) => s.setDraftText);
  const draftTurnId = useChatStore((s) => getDraftSession(s.sessions, s.activeId).draftTurnId);
  const setDraftTurnId = useChatStore((s) => s.setDraftTurnId);
  const insertAttachment = useChatStore((s) => s.insertAttachment);
  const ensureConversationId = useChatStore((s) => s.ensureConversationId);
  const setEnableThinking = useChatStore((s) => s.setEnableThinking);
  const setReasoningEffort = useChatStore((s) => s.setReasoningEffort);

  const canvasEnabled = useWorkspaceStore((s) => s.canvasEnabled);
  const canvasArtifact = useWorkspaceStore((s) => s.canvasArtifact);
  const canvasPresentation = useWorkspaceStore((s) => s.canvasPresentation);
  const setCanvasPresentation = useWorkspaceStore((s) => s.setCanvasPresentation);
  const closeCanvas = useWorkspaceStore((s) => s.closeCanvas);

  const isDesktopLg = useMediaQuery("(min-width: 1024px)");
  const isDesktopXl = useMediaQuery("(min-width: 1280px)");

  const [desktopSidebarOpen, setDesktopSidebarOpen] = useState(true);
  const [desktopWorkspaceOpen, setDesktopWorkspaceOpen] = useState(false);
  const [mobileSidebarOpen, setMobileSidebarOpen] = useState(false);
  const [mobileWorkspaceOpen, setMobileWorkspaceOpen] = useState(false);
  const [previewState, setPreviewState] = useState<{
    file: PreviewableFile;
    fromWorkspace: boolean;
  } | null>(null);
  const [profileOpen, setProfileOpen] = useState(false);
  const [knowledgeOpen, setKnowledgeOpen] = useState(false);

  // 启动会话列表拉取与全局 SSE 状态流。
  useEffect(() => initChat(), [initChat]);

  // 切换会话时收起当前打开的图解画布/展开窗，避免旧会话图解残留。
  useEffect(() => {
    closeCanvas();
  }, [activeId, closeCanvas]);

  const showSidecarCanvas = Boolean(
    canvasEnabled && isDesktopLg && canvasArtifact && canvasPresentation === "sidecar",
  );
  const showCenteredCanvas = Boolean(canvasArtifact && !showSidecarCanvas);

  // 打开右侧分屏画布时自动让出工作区侧栏空间；在 1024~1279px 屏宽下同步收起左侧边栏。
  useEffect(() => {
    if (!showSidecarCanvas) return;
    setDesktopWorkspaceOpen(false);
    if (!isDesktopXl) setDesktopSidebarOpen(false);
  }, [showSidecarCanvas, isDesktopXl]);

  const toggleWorkspace = useCallback(() => {
    if (isDesktopXl) {
      setDesktopWorkspaceOpen((v) => {
        if (!v) closeCanvas();
        return !v;
      });
    } else {
      setMobileWorkspaceOpen((v) => !v);
    }
  }, [closeCanvas, isDesktopXl]);

  const openWorkspacePreview = useCallback(
    (file: WorkspaceFile) => {
      clearOutputNewFlag(file.name);
      setPreviewState({ file, fromWorkspace: true });
    },
    [clearOutputNewFlag],
  );

  const openAttachmentPreview = useCallback((file: PreviewableFile) => {
    setPreviewState({ file, fromWorkspace: false });
  }, []);

  const selectConversation = useCallback(
    (id: string) => {
      selectChatConversation(id);
      setMobileSidebarOpen(false);
    },
    [selectChatConversation],
  );

  const createConversation = useCallback(() => {
    void createChatConversation();
    setMobileSidebarOpen(false);
  }, [createChatConversation]);

  const openProfile = useCallback(() => {
    setMobileSidebarOpen(false);
    setProfileOpen(true);
  }, []);

  const openKnowledge = useCallback(() => {
    setMobileSidebarOpen(false);
    setKnowledgeOpen(true);
  }, []);

  const insertKnowledgeSnippet = useCallback(
    (text: string) => {
      setDraftText(text);
      setKnowledgeOpen(false);
    },
    [setDraftText],
  );

  const handleCloseCenteredCanvas = useCallback(() => {
    // 若用户开启了画布模式且当前为桌面端，从居中态退回右侧分屏画布；否则直接关闭。
    if (canvasEnabled && isDesktopLg) {
      setCanvasPresentation("sidecar");
    } else {
      closeCanvas();
    }
  }, [canvasEnabled, closeCanvas, isDesktopLg, setCanvasPresentation]);

  if (!user) return null;

  const activeConversation = conversations.find((c) => c.id === activeId) ?? null;
  const streaming = Boolean(activeSession.activeRun);
  const isEmpty = activeSession.messages.length === 0 && !activeSession.loadingMessages;

  const composerNode = (
    <Composer
      conversationId={activeId}
      blocks={draftBlocks}
      onChangeBlocks={setDraftBlocks}
      onInsertAttachment={insertAttachment}
      draftTurnId={draftTurnId}
      onDraftTurnIdChange={setDraftTurnId}
      streaming={streaming}
      centered={isEmpty}
      enableThinking={enableThinking}
      reasoningEffort={reasoningEffort}
      onEnableThinkingChange={setEnableThinking}
      onReasoningEffortChange={setReasoningEffort}
      ensureConversationId={ensureConversationId}
      contextUsage={isEmpty ? null : activeSession.contextUsage}
      onSend={sendMessage}
      onStop={stopGeneration}
    />
  );

  const sidebarProps = {
    user,
    conversations,
    loading: loadingConversations,
    activeId,
    onSelect: selectConversation,
    onCreate: createConversation,
    onRename: renameConversation,
    onDelete: deleteConversation,
    onOpenProfile: openProfile,
    onOpenKnowledge: openKnowledge,
    onLogout: logout,
  };

  const workspaceProps = {
    hasConversation: Boolean(activeId),
    files: activeSession.outputs,
    loading: activeSession.loadingOutputs,
    error: activeSession.outputError,
    newPaths: activeSession.newOutputPaths,
    onRefresh: () => void refreshOutputs(),
    onPreview: openWorkspacePreview,
  };

  const mainStageNode = (
    <main
      id="main-content"
      className="flex h-full min-h-0 min-w-0 flex-1 flex-col overflow-hidden bg-background"
    >
      <ChatHeader
        title={activeConversation?.title || "新对话"}
        hasMessages={!isEmpty}
        streaming={streaming}
        workspaceCount={activeSession.outputs.length}
        hasNewFiles={activeSession.newOutputPaths.size > 0}
        sidebarOpen={desktopSidebarOpen}
        workspaceOpen={isDesktopXl ? desktopWorkspaceOpen : mobileWorkspaceOpen}
        onOpenMobileSidebar={() => setMobileSidebarOpen(true)}
        onOpenDesktopSidebar={() => setDesktopSidebarOpen(true)}
        onCreateConversation={createConversation}
        onToggleWorkspace={toggleWorkspace}
      />

      {isEmpty ? (
        <div className="min-h-0 flex-1 overflow-y-auto thin-scrollbar">
          <EmptyState
            username={user.username}
            onPickPrompt={setDraftText}
            onOpenKnowledge={openKnowledge}
            onOpenProfile={openProfile}
            composer={composerNode}
          />
        </div>
      ) : (
        <>
          <MessageList
            messages={activeSession.messages}
            loading={activeSession.loadingMessages}
            streaming={streaming}
            onRetry={retryMessage}
            onPreviewAttachment={openAttachmentPreview}
          />
          {composerNode}
        </>
      )}
    </main>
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
        <div className="hidden w-[260px] shrink-0 border-r border-foreground/[0.05] dark:border-white/[0.06] lg:block">
          <ConversationSidebar
            {...sidebarProps}
            onCollapseDesktop={() => setDesktopSidebarOpen(false)}
          />
        </div>
      )}

      <Sheet open={mobileSidebarOpen} onOpenChange={setMobileSidebarOpen}>
        <SheetContent side="left" className="w-[276px] p-0">
          <SheetTitle className="sr-only">会话历史</SheetTitle>
          <ConversationSidebar
            {...sidebarProps}
            onCloseMobile={() => setMobileSidebarOpen(false)}
          />
        </SheetContent>
      </Sheet>

      <div className="flex min-h-0 min-w-0 flex-1 overflow-hidden">
        <ResizablePanelGroup orientation="horizontal" className="size-full">
          <ResizablePanel
            id="main-stage"
            defaultSize={showSidecarCanvas ? "45%" : isDesktopXl && desktopWorkspaceOpen ? "70%" : "100%"}
            minSize="32%"
          >
            {mainStageNode}
          </ResizablePanel>

          {showSidecarCanvas && canvasArtifact && (
            <>
              <ResizableHandle withHandle />
              <ResizablePanel id="sidecar-canvas" defaultSize="55%" minSize="34%">
                <HtmlCanvasPanel
                  key={canvasArtifact.code}
                  title={canvasArtifact.title}
                  code={canvasArtifact.code}
                  initialTheme={canvasArtifact.initialTheme}
                  presentation="sidecar"
                  onExpandCentered={() => setCanvasPresentation("centered")}
                  onClose={closeCanvas}
                />
              </ResizablePanel>
            </>
          )}

          {!showSidecarCanvas && isDesktopXl && desktopWorkspaceOpen && (
            <>
              <ResizableHandle withHandle />
              <ResizablePanel id="desktop-workspace" defaultSize="30%" minSize="22%" maxSize="48%">
                <WorkspacePanel
                  {...workspaceProps}
                  onCollapseDesktop={() => setDesktopWorkspaceOpen(false)}
                />
              </ResizablePanel>
            </>
          )}
        </ResizablePanelGroup>
      </div>

      {showCenteredCanvas && canvasArtifact && (
        <Dialog
          open
          onOpenChange={(open) => {
            if (!open) handleCloseCenteredCanvas();
          }}
        >
          <DialogContent
            showCloseButton={false}
            className="flex h-[min(86dvh,780px)] w-[calc(100%-2rem)] max-w-[min(92vw,1160px)] flex-col gap-0 overflow-hidden p-0"
          >
            <DialogTitle className="sr-only">{canvasArtifact.title}</DialogTitle>
            <HtmlCanvasPanel
              key={canvasArtifact.code}
              title={canvasArtifact.title}
              code={canvasArtifact.code}
              initialTheme={canvasArtifact.initialTheme}
              presentation="centered"
              onClose={handleCloseCenteredCanvas}
            />
          </DialogContent>
        </Dialog>
      )}

      <Sheet open={mobileWorkspaceOpen} onOpenChange={setMobileWorkspaceOpen}>
        <SheetContent side="right" className="w-[340px] p-0 sm:max-w-[380px]">
          <SheetTitle className="sr-only">工作区产物</SheetTitle>
          <WorkspacePanel
            {...workspaceProps}
            onCloseMobile={() => setMobileWorkspaceOpen(false)}
          />
        </SheetContent>
      </Sheet>

      {previewState && (
        <Suspense fallback={null}>
          <ArtifactPreviewDialog
            file={previewState.file}
            files={previewState.fromWorkspace ? activeSession.outputs : undefined}
            onSelectFile={(next) => {
              clearOutputNewFlag(next.name);
              setPreviewState({ file: next, fromWorkspace: true });
            }}
            onClose={() => setPreviewState(null)}
          />
        </Suspense>
      )}

      {profileOpen && (
        <Suspense fallback={null}>
          <LearnerProfileDialog open={profileOpen} onOpenChange={setProfileOpen} />
        </Suspense>
      )}

      {knowledgeOpen && (
        <Suspense fallback={null}>
          <KnowledgeBaseSheet
            open={knowledgeOpen}
            onOpenChange={setKnowledgeOpen}
            onInsertSnippet={insertKnowledgeSnippet}
          />
        </Suspense>
      )}

      {registrationApiKey && (
        <Suspense fallback={null}>
          <ApiKeySecretDialog
            open
            secret={registrationApiKey}
            onOpenChange={(next) => {
              if (!next) dismissRegistrationApiKey();
            }}
          />
        </Suspense>
      )}
    </div>
  );
}
