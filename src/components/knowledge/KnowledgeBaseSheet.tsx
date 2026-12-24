// KnowledgeBaseSheet.tsx 基于 TanStack Query 与 react-dropzone 提供个人知识库管理与向量检索预览。
import { useCallback, useMemo, useState, type FormEvent } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  ArrowUpRight,
  BookOpen,
  CheckCircle2,
  CircleAlert,
  FileText,
  FolderPlus,
  Loader2,
  Search,
  Trash2,
  Upload,
  X,
} from "lucide-react";
import { useDropzone } from "react-dropzone";
import { toast } from "sonner";

import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { ScrollArea } from "@/components/ui/scroll-area";
import { Sheet, SheetClose, SheetContent, SheetTitle } from "@/components/ui/sheet";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { api } from "@/lib/api";
import { formatUserError } from "@/lib/errors";
import {
  ALLOWED_DOCUMENT_EXTS,
  formatBytes,
  validateKnowledgeFile,
} from "@/lib/files";
import { formatShortTime } from "@/lib/format";
import { cn } from "@/lib/utils";
import type {
  KnowledgeCollection,
  KnowledgeDocument,
} from "@/types/api";

interface KnowledgeBaseSheetProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onInsertSnippet: (text: string) => void;
}

type PendingDelete =
  | { kind: "collection"; item: KnowledgeCollection }
  | { kind: "document"; item: KnowledgeDocument };

function EmptyNotice({ children }: { children: string }) {
  return (
    <div className="rounded-xl bg-muted/45 p-6 text-center text-xs leading-relaxed text-muted-foreground">
      {children}
    </div>
  );
}

/** 个人知识库管理抽屉：集合管理、文档批量/拖拽入库与按集合过滤的向量检索预览。 */
export function KnowledgeBaseSheet({
  open,
  onOpenChange,
  onInsertSnippet,
}: KnowledgeBaseSheetProps) {
  const queryClient = useQueryClient();
  const [preferredId, setPreferredId] = useState("");
  const [uploading, setUploading] = useState(false);
  const [newName, setNewName] = useState("");
  const [newDesc, setNewDesc] = useState("");
  const [showCreateForm, setShowCreateForm] = useState(false);
  const [searchQuery, setSearchQuery] = useState("");
  const [searchCollectionId, setSearchCollectionId] = useState("");
  const [pendingDelete, setPendingDelete] = useState<PendingDelete | null>(null);

  const overviewQuery = useQuery({
    queryKey: ["knowledge-bases"],
    queryFn: ({ signal }) => api.listKnowledgeBases(signal),
    enabled: open,
  });

  const overview = overviewQuery.data ?? null;
  const collections = overview?.collections ?? [];
  const loading = overviewQuery.isPending;
  const selectedId =
    preferredId && collections.some((c) => c.id === preferredId)
      ? preferredId
      : (collections[0]?.id ?? "");

  const docsQuery = useQuery({
    queryKey: ["knowledge-documents", selectedId],
    queryFn: ({ signal }) => api.listKnowledgeDocuments(selectedId, signal),
    enabled: open && Boolean(selectedId),
  });
  const documents = selectedId ? (docsQuery.data ?? []) : [];
  const loadingDocs = docsQuery.isFetching;

  const invalidateKnowledge = useCallback(
    async (collectionId?: string) => {
      await queryClient.invalidateQueries({ queryKey: ["knowledge-bases"] });
      if (collectionId) {
        await queryClient.invalidateQueries({ queryKey: ["knowledge-documents", collectionId] });
      }
    },
    [queryClient],
  );

  const createMutation = useMutation({
    mutationFn: (payload: { name: string; description: string }) => api.createKnowledgeBase(payload),
    async onSuccess(created) {
      setNewName("");
      setNewDesc("");
      setShowCreateForm(false);
      setPreferredId(created.id);
      toast.success(`已创建知识库「${created.name}」`);
      await invalidateKnowledge(created.id);
    },
    onError(err: unknown) {
      toast.error(formatUserError(err, "创建知识库失败"));
    },
  });

  const deleteMutation = useMutation({
    mutationFn: async (target: PendingDelete) => {
      if (target.kind === "collection") {
        await api.deleteKnowledgeBase(target.item.id);
      } else {
        await api.deleteKnowledgeDocument(target.item.collection_id, target.item.id);
      }
      return target;
    },
    async onSuccess(target) {
      if (target.kind === "collection") {
        if (searchCollectionId === target.item.id) setSearchCollectionId("");
        toast.success(`已删除知识库「${target.item.name}」`);
        await invalidateKnowledge();
      } else {
        toast.success(`已移除「${target.item.filename}」`);
        await invalidateKnowledge(target.item.collection_id);
      }
      setPendingDelete(null);
    },
    onError(err: unknown) {
      toast.error(formatUserError(err, "删除失败"));
    },
  });

  const searchMutation = useMutation({
    mutationFn: (payload: { query: string; collection_id?: string; limit: number }) =>
      api.searchKnowledgeBases(payload),
    onError(err: unknown) {
      toast.error(formatUserError(err, "检索失败"));
    },
  });

  const handleCreateCollection = (e: FormEvent) => {
    e.preventDefault();
    const clean = newName.trim();
    if (!clean) return;
    createMutation.mutate({ name: clean, description: newDesc.trim() });
  };

  const confirmDelete = () => {
    if (pendingDelete) deleteMutation.mutate(pendingDelete);
  };

  const uploadFileList = useCallback(
    async (incoming: File[]) => {
      if (!selectedId || incoming.length === 0) return;
      const validFiles: File[] = [];
      for (const file of incoming) {
        const err = validateKnowledgeFile(file);
        if (err) toast.error(`${file.name}：${err}`);
        else validFiles.push(file);
      }
      if (validFiles.length === 0) return;

      setUploading(true);
      let okCount = 0;
      try {
        for (const file of validFiles) {
          try {
            const doc = await api.uploadKnowledgeDocument(selectedId, file);
            if (doc.status === "ready") okCount += 1;
            else toast.warning(`${file.name}：${formatUserError(doc.error, "未能提取有效文本")}`);
          } catch (err) {
            toast.error(`${file.name}：${formatUserError(err, "上传失败")}`);
          }
        }
        if (okCount > 0) {
          toast.success(`已入库并索引 ${okCount} 篇文档，新开会话即可跨会话检索`);
        }
        await invalidateKnowledge(selectedId);
      } finally {
        setUploading(false);
      }
    },
    [selectedId, invalidateKnowledge],
  );

  const acceptMap = useMemo(
    () => ({ "application/octet-stream": ALLOWED_DOCUMENT_EXTS }),
    [],
  );

  const { getRootProps, getInputProps, isDragActive, open: openUploadDialog } = useDropzone({
    noClick: true,
    noKeyboard: true,
    disabled: uploading || !selectedId,
    accept: acceptMap,
    onDrop: (accepted, rejected) => {
      const files = [...accepted, ...rejected.map((r) => r.file)];
      if (files.length > 0) void uploadFileList(files);
    },
  });

  const handleSearch = (e: FormEvent) => {
    e.preventDefault();
    const q = searchQuery.trim();
    if (!q) return;
    searchMutation.mutate({
      query: q,
      collection_id: searchCollectionId || undefined,
      limit: 6,
    });
  };

  const creating = createMutation.isPending;
  const deleteBusy = deleteMutation.isPending;
  const searching = searchMutation.isPending;
  const hits = searchMutation.data ?? null;
  const selectedCollection = collections.find((c) => c.id === selectedId) ?? null;
  const isCreateExpanded = showCreateForm || collections.length === 0;

  return (
    <Sheet open={open} onOpenChange={onOpenChange}>
      <SheetContent side="right" className="flex w-full flex-col gap-0 p-0 sm:max-w-[500px]">
        <div className="flex h-13 shrink-0 items-center justify-between gap-2 border-b border-foreground/[0.05] px-4 dark:border-white/[0.06]">
          <div className="flex min-w-0 items-center gap-2">
            <BookOpen className="size-4 shrink-0 text-primary" aria-hidden="true" />
            <SheetTitle className="truncate font-serif text-[16px] font-medium">个人知识库</SheetTitle>
          </div>
          <div className="flex shrink-0 items-center gap-2">
            {overview && (
              <span className="font-mono text-[11px] tabular-nums text-muted-foreground">
                {overview.total_docs} 篇 · {formatBytes(overview.total_bytes)}
              </span>
            )}
            <SheetClose asChild>
              <Button
                type="button"
                variant="ghost"
                size="icon-xs"
                aria-label="关闭个人知识库"
                className="text-muted-foreground hover:text-foreground"
              >
                <X className="size-4" aria-hidden="true" />
              </Button>
            </SheetClose>
          </div>
        </div>

        {loading && !overview ? (
          <div className="flex flex-1 items-center justify-center gap-2 text-xs text-muted-foreground">
            <Loader2 className="size-4 animate-spin text-primary" aria-hidden="true" />
            <span>正在加载个人知识库…</span>
          </div>
        ) : (
          <Tabs defaultValue="manage" className="flex min-h-0 flex-1 flex-col">
            <div className="shrink-0 border-b border-foreground/[0.05] px-4 py-2.5 dark:border-white/[0.06]">
              <TabsList className="grid h-8.5 w-full grid-cols-2">
                <TabsTrigger value="manage" className="text-xs">
                  课程资料管理
                </TabsTrigger>
                <TabsTrigger value="search" className="text-xs">
                  向量检索预览
                </TabsTrigger>
              </TabsList>
            </div>

            <ScrollArea className="min-h-0 flex-1">
              <TabsContent value="manage" className="m-0 space-y-4 p-4">
                <div className="flex items-center justify-between gap-2">
                  <p className="text-[11.5px] leading-relaxed text-muted-foreground">
                    上传 PDF、Word、Markdown 或代码笔记，所有会话自动检索。
                  </p>
                  {collections.length > 0 && (
                    <Button
                      type="button"
                      size="xs"
                      variant={showCreateForm ? "secondary" : "ghost"}
                      onClick={() => setShowCreateForm((v) => !v)}
                      className="shrink-0 gap-1 rounded-full px-2.5 text-[11.5px]"
                    >
                      <FolderPlus className="size-3.5 text-primary" aria-hidden="true" />
                      <span>{showCreateForm ? "收起" : "新建集合"}</span>
                    </Button>
                  )}
                </div>

                {isCreateExpanded && (
                  <Card className="p-3.5">
                    <form onSubmit={handleCreateCollection} className="space-y-2">
                      <div className="flex items-center gap-1.5 text-xs font-medium text-foreground">
                        <FolderPlus className="size-3.5 text-primary" aria-hidden="true" />
                        <span>新建课程 / 专题集合</span>
                      </div>
                      <div className="flex gap-2">
                        <Input
                          value={newName}
                          onChange={(e) => setNewName(e.target.value)}
                          placeholder="例如：操作系统 408 / 分布式论文…"
                          maxLength={120}
                          className="h-8 text-xs"
                        />
                        <Button type="submit" size="sm" disabled={creating || !newName.trim()} className="shrink-0">
                          {creating ? <Loader2 className="size-3.5 animate-spin" /> : "创建"}
                        </Button>
                      </div>
                      <Input
                        value={newDesc}
                        onChange={(e) => setNewDesc(e.target.value)}
                        placeholder="可选说明（如教材版本、学期范围）"
                        maxLength={500}
                        className="h-8 text-xs"
                      />
                    </form>
                  </Card>
                )}

                {collections.length > 0 ? (
                  <div className="space-y-2">
                    <div className="text-[11.5px] font-medium text-muted-foreground">知识库集合</div>
                    <div className="flex flex-wrap gap-1.5">
                      {collections.map((col) => {
                        const active = col.id === selectedId;
                        return (
                          <button
                            key={col.id}
                            type="button"
                            onClick={() => setPreferredId(col.id)}
                            className={cn(
                              "max-w-[200px] cursor-pointer truncate rounded-full px-3 py-1.5 text-left text-xs transition-colors",
                              active
                                ? "bg-accent-soft font-medium text-accent"
                                : "bg-card text-muted-foreground shadow-control ring-1 ring-foreground/[0.05] hover:text-foreground dark:ring-white/[0.07]",
                            )}
                          >
                            {col.name} ({col.doc_count})
                          </button>
                        );
                      })}
                    </div>
                  </div>
                ) : (
                  <EmptyNotice>
                    还没有个人知识库集合，先在上方创建一个课程或专题集合吧。
                  </EmptyNotice>
                )}

                {selectedCollection && (
                  <div
                    {...getRootProps()}
                    className={cn(
                      "mt-3 space-y-3 rounded-xl border border-transparent border-t-foreground/[0.06] pt-4 transition-colors dark:border-t-white/[0.07]",
                      isDragActive && "border-dashed border-primary bg-accent-soft/40 p-3",
                    )}
                  >
                    <input {...getInputProps()} accept={ALLOWED_DOCUMENT_EXTS.join(",")} />
                    <div className="flex items-center justify-between gap-2">
                      <div className="min-w-0">
                        <div className="truncate text-xs font-semibold text-foreground">
                          {selectedCollection.name}
                        </div>
                        {selectedCollection.description && (
                          <div className="truncate text-[11px] text-muted-foreground">
                            {selectedCollection.description}
                          </div>
                        )}
                      </div>
                      <div className="flex shrink-0 items-center gap-1">
                        <Button
                          type="button"
                          size="sm"
                          variant="secondary"
                          disabled={uploading}
                          onClick={openUploadDialog}
                          className="gap-1.5 rounded-xl"
                        >
                          {uploading ? (
                            <Loader2 className="size-3.5 animate-spin" aria-hidden="true" />
                          ) : (
                            <Upload className="size-3.5" aria-hidden="true" />
                          )}
                          <span>{uploading ? "解析索引中…" : "上传文档"}</span>
                        </Button>
                        <Button
                          type="button"
                          size="icon-xs"
                          variant="ghost"
                          aria-label={`删除知识库 ${selectedCollection.name}`}
                          title={`删除集合「${selectedCollection.name}」`}
                          onClick={() => setPendingDelete({ kind: "collection", item: selectedCollection })}
                          className="text-muted-foreground hover:text-destructive"
                        >
                          <Trash2 className="size-3.5" aria-hidden="true" />
                        </Button>
                      </div>
                    </div>

                    {loadingDocs ? (
                      <div className="flex items-center justify-center gap-2 py-6 text-xs text-muted-foreground">
                        <Loader2 className="size-3.5 animate-spin text-primary" aria-hidden="true" />
                        <span>加载文档列表…</span>
                      </div>
                    ) : documents.length === 0 ? (
                      <EmptyNotice>
                        暂无文档，点击「上传文档」或直接拖拽 PDF、Word、Markdown、代码文件到此处。
                      </EmptyNotice>
                    ) : (
                      <ul className="space-y-2">
                        {documents.map((doc) => (
                          <li
                            key={doc.id}
                            className="flex items-start justify-between gap-2 rounded-xl bg-card p-3 text-xs shadow-control ring-1 ring-foreground/[0.05] dark:ring-white/[0.07]"
                          >
                            <div className="flex min-w-0 items-start gap-2">
                              <FileText className="mt-0.5 size-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
                              <div className="min-w-0">
                                <div className="truncate font-medium text-foreground">{doc.filename}</div>
                                <div className="mt-0.5 flex flex-wrap items-center gap-2 text-[11px] text-muted-foreground">
                                  <span className="font-mono tabular-nums">{formatBytes(doc.size)}</span>
                                  {doc.status === "ready" ? (
                                    <span className="inline-flex items-center gap-1 text-success">
                                      <CheckCircle2 className="size-3" aria-hidden="true" />
                                      已索引 {doc.chunk_count} 段
                                    </span>
                                  ) : doc.status === "failed" ? (
                                    <span className="inline-flex items-center gap-1 text-destructive">
                                      <CircleAlert className="size-3" aria-hidden="true" />
                                      {formatUserError(doc.error, "索引失败")}
                                    </span>
                                  ) : (
                                    <span>索引中…</span>
                                  )}
                                  {formatShortTime(doc.created_at) && (
                                    <span>{formatShortTime(doc.created_at)}</span>
                                  )}
                                </div>
                              </div>
                            </div>
                            <Button
                              type="button"
                              variant="ghost"
                              size="icon-xs"
                              aria-label={`删除文档 ${doc.filename}`}
                              onClick={() => setPendingDelete({ kind: "document", item: doc })}
                              className="shrink-0 text-muted-foreground hover:text-destructive"
                            >
                              <Trash2 className="size-3.5" aria-hidden="true" />
                            </Button>
                          </li>
                        ))}
                      </ul>
                    )}
                  </div>
                )}
              </TabsContent>

              <TabsContent value="search" className="m-0 space-y-3 p-4">
                <form onSubmit={handleSearch} className="space-y-2">
                  <div className="flex gap-2">
                    <Input
                      value={searchQuery}
                      onChange={(e) => setSearchQuery(e.target.value)}
                      placeholder="输入关键词或问题测试个人知识库召回…"
                      maxLength={200}
                      className="h-8 text-xs"
                    />
                    <Button type="submit" size="sm" disabled={searching || !searchQuery.trim()} className="shrink-0 gap-1.5">
                      {searching ? (
                        <Loader2 className="size-3.5 animate-spin" aria-hidden="true" />
                      ) : (
                        <Search className="size-3.5" aria-hidden="true" />
                      )}
                      <span>检索</span>
                    </Button>
                  </div>

                  {collections.length > 0 && (
                    <div className="flex flex-wrap items-center gap-1.5">
                      <Button
                        type="button"
                        size="xs"
                        variant={searchCollectionId === "" ? "default" : "secondary"}
                        onClick={() => setSearchCollectionId("")}
                        className="h-6 rounded-full px-2.5 text-[11px]"
                      >
                        全部集合
                      </Button>
                      {collections.map((col) => (
                        <Button
                          key={col.id}
                          type="button"
                          size="xs"
                          variant={searchCollectionId === col.id ? "default" : "secondary"}
                          onClick={() => setSearchCollectionId(col.id)}
                          className="h-6 max-w-[160px] truncate rounded-full px-2.5 text-[11px]"
                        >
                          {col.name}
                        </Button>
                      ))}
                    </div>
                  )}
                </form>

                {hits === null ? (
                  <EmptyNotice>
                    输入概念、公式或课程术语，验证上传资料是否已成功进入向量检索索引。
                  </EmptyNotice>
                ) : hits.length === 0 ? (
                  <EmptyNotice>
                    未命中相关片段，请确认已上传文档或切换检索范围。
                  </EmptyNotice>
                ) : (
                  <ul className="space-y-2.5">
                    {hits.map((hit, idx) => (
                      <li
                        key={`${hit.document_id}-${idx}`}
                        className="space-y-1.5 rounded-xl bg-card p-3 text-xs shadow-control ring-1 ring-foreground/[0.05] dark:ring-white/[0.07]"
                      >
                        <div className="flex items-center justify-between gap-2">
                          <span className="truncate font-medium text-foreground">
                            {hit.filename}
                            {hit.heading ? ` · ${hit.heading}` : ""}
                          </span>
                          <div className="flex shrink-0 items-center gap-1.5">
                            <Badge variant="secondary" className="px-1.5 py-0 text-[10.5px]">
                              {hit.collection_name}
                            </Badge>
                            {Number.isFinite(hit.score) && (
                              <span
                                title="余弦相似度"
                                className="font-mono text-[10px] tabular-nums text-muted-foreground"
                              >
                                {hit.score.toFixed(3)}
                              </span>
                            )}
                          </div>
                        </div>
                        <p className="line-clamp-5 whitespace-pre-wrap leading-relaxed text-muted-foreground">
                          {hit.body}
                        </p>
                        <div className="flex justify-end pt-0.5">
                          <Button
                            type="button"
                            variant="ghost"
                            size="xs"
                            onClick={() =>
                              onInsertSnippet(
                                `请结合我个人知识库《${hit.collection_name} / ${hit.filename}${hit.heading ? ` - ${hit.heading}` : ""}》中的以下内容为我深入讲解：\n\n${hit.body.slice(0, 600)}`,
                              )
                            }
                            className="h-7 text-[11px] text-accent hover:bg-accent-soft hover:text-accent"
                          >
                            <span>带入提问</span>
                            <ArrowUpRight className="size-3" aria-hidden="true" />
                          </Button>
                        </div>
                      </li>
                    ))}
                  </ul>
                )}
              </TabsContent>
            </ScrollArea>
          </Tabs>
        )}

        <AlertDialog open={Boolean(pendingDelete)} onOpenChange={(o) => !o && setPendingDelete(null)}>
          <AlertDialogContent>
            <AlertDialogHeader>
              <AlertDialogTitle>
                {pendingDelete?.kind === "collection" ? "确认删除该知识库集合？" : "确认移除该文档？"}
              </AlertDialogTitle>
              <AlertDialogDescription>
                {pendingDelete?.kind === "collection"
                  ? `将永久删除集合「${pendingDelete.item.name}」内的全部 ${pendingDelete.item.doc_count} 篇文档及检索索引，操作无法撤销。`
                  : `将从知识库中永久移除「${pendingDelete?.item.filename ?? ""}」及其索引分块，操作无法撤销。`}
              </AlertDialogDescription>
            </AlertDialogHeader>
            <AlertDialogFooter>
              <AlertDialogCancel autoFocus disabled={deleteBusy}>
                取消
              </AlertDialogCancel>
              <AlertDialogAction
                onClick={confirmDelete}
                disabled={deleteBusy}
                className="bg-destructive text-destructive-foreground hover:bg-destructive/90"
              >
                {deleteBusy ? "删除中…" : "确认删除"}
              </AlertDialogAction>
            </AlertDialogFooter>
          </AlertDialogContent>
        </AlertDialog>
      </SheetContent>
    </Sheet>
  );
}
