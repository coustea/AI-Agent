import { useCallback, useEffect, useRef, useState, type ChangeEvent, type FormEvent } from "react";
import {
  BookOpen,
  CheckCircle2,
  CircleAlert,
  FileText,
  FolderPlus,
  Loader2,
  Search,
  Trash2,
  Upload,
} from "lucide-react";
import { toast } from "sonner";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Sheet, SheetContent, SheetTitle } from "@/components/ui/sheet";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { api } from "@/lib/api";
import { formatBytes, formatShortTime } from "@/lib/files";
import { cn } from "@/lib/utils";
import type {
  KnowledgeCollection,
  KnowledgeDocument,
  KnowledgeOverview,
  KnowledgeSearchHit,
} from "@/types/api";

interface KnowledgeBaseSheetProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
}

// 与后端 storage/files.py 的非图片文档/代码白名单保持一致。
const ACCEPTED_DOCS =
  ".pdf,.docx,.doc,.md,.txt,.log,.csv,.json,.yaml,.yml,.toml,.ini,.xml,.py,.go,.js,.ts,.sql";

/** 个人知识库管理抽屉：集合管理、文档批量入库、配额展示与混合检索即时预览。 */
export function KnowledgeBaseSheet({ open, onOpenChange }: KnowledgeBaseSheetProps) {
  const [overview, setOverview] = useState<KnowledgeOverview | null>(null);
  const [selectedId, setSelectedId] = useState<string>("");
  const [documents, setDocuments] = useState<KnowledgeDocument[]>([]);
  const [loading, setLoading] = useState(false);
  const [loadingDocs, setLoadingDocs] = useState(false);
  const [creating, setCreating] = useState(false);
  const [uploading, setUploading] = useState(false);
  const [newName, setNewName] = useState("");
  const [newDesc, setNewDesc] = useState("");
  const [searchQuery, setSearchQuery] = useState("");
  const [searching, setSearching] = useState(false);
  const [hits, setHits] = useState<KnowledgeSearchHit[] | null>(null);
  const fileInputRef = useRef<HTMLInputElement | null>(null);

  // 拉取集合概览与用户配额，若先前选中的集合已被删除则回退到首个集合。
  const loadOverview = useCallback(async (signal?: AbortSignal) => {
    setLoading(true);
    try {
      const data = await api.listKnowledgeBases(signal);
      setOverview(data);
      setSelectedId((prev) => {
        if (prev && data.collections.some((c) => c.id === prev)) return prev;
        return data.collections[0]?.id ?? "";
      });
    } catch (err) {
      if ((err as Error).name === "AbortError") return;
      toast.error(err instanceof Error ? err.message : "加载个人知识库失败");
    } finally {
      if (!signal?.aborted) setLoading(false);
    }
  }, []);

  const loadDocuments = useCallback(async (collectionId: string, signal?: AbortSignal) => {
    if (!collectionId) {
      setDocuments([]);
      return;
    }
    setLoadingDocs(true);
    try {
      const rows = await api.listKnowledgeDocuments(collectionId, signal);
      setDocuments(rows);
    } catch (err) {
      if ((err as Error).name === "AbortError") return;
      toast.error(err instanceof Error ? err.message : "加载文档列表失败");
    } finally {
      if (!signal?.aborted) setLoadingDocs(false);
    }
  }, []);

  useEffect(() => {
    if (!open) return;
    const ctrl = new AbortController();
    void loadOverview(ctrl.signal);
    return () => ctrl.abort();
  }, [open, loadOverview]);

  useEffect(() => {
    if (!open) return;
    const ctrl = new AbortController();
    void loadDocuments(selectedId, ctrl.signal);
    return () => ctrl.abort();
  }, [open, selectedId, loadDocuments]);

  const handleCreateCollection = async (e: FormEvent) => {
    e.preventDefault();
    const clean = newName.trim();
    if (!clean) return;
    setCreating(true);
    try {
      const created = await api.createKnowledgeBase({ name: clean, description: newDesc.trim() });
      setNewName("");
      setNewDesc("");
      setSelectedId(created.id);
      toast.success(`已创建知识库「${created.name}」`);
      await loadOverview();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "创建知识库失败");
    } finally {
      setCreating(false);
    }
  };

  const handleDeleteCollection = async (col: KnowledgeCollection) => {
    try {
      await api.deleteKnowledgeBase(col.id);
      toast.success(`已删除知识库「${col.name}」`);
      await loadOverview();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "删除知识库失败");
    }
  };

  // 逐篇上传以便单篇解析失败或超配额时仍保留其余文档结果，最后统一刷新概览与列表。
  const handleUploadFiles = async (e: ChangeEvent<HTMLInputElement>) => {
    const files = Array.from(e.target.files ?? []);
    e.target.value = "";
    if (!selectedId || files.length === 0) return;
    setUploading(true);
    let okCount = 0;
    try {
      for (const file of files) {
        try {
          const doc = await api.uploadKnowledgeDocument(selectedId, file);
          if (doc.status === "ready") okCount += 1;
          else toast.warning(`${file.name}：${doc.error || "未能提取有效文本"}`);
        } catch (err) {
          toast.error(`${file.name}：${err instanceof Error ? err.message : "上传失败"}`);
        }
      }
      if (okCount > 0) {
        toast.success(`已入库并索引 ${okCount} 篇文档，新开会话即可跨会话检索`);
      }
      await Promise.all([loadOverview(), loadDocuments(selectedId)]);
    } finally {
      setUploading(false);
    }
  };

  const handleDeleteDoc = async (doc: KnowledgeDocument) => {
    try {
      await api.deleteKnowledgeDocument(doc.collection_id, doc.id);
      toast.success(`已移除「${doc.filename}」`);
      await Promise.all([loadOverview(), loadDocuments(doc.collection_id)]);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "删除文档失败");
    }
  };

  const handleSearch = async (e: FormEvent) => {
    e.preventDefault();
    const q = searchQuery.trim();
    if (!q) return;
    setSearching(true);
    try {
      const rows = await api.searchKnowledgeBases({ query: q, limit: 6 });
      setHits(rows);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "检索失败");
    } finally {
      setSearching(false);
    }
  };

  const selectedCollection = overview?.collections.find((c) => c.id === selectedId) ?? null;
  const usagePct =
    overview && overview.max_bytes > 0
      ? Math.min(100, Math.round((overview.total_bytes / overview.max_bytes) * 100))
      : 0;

  return (
    <Sheet open={open} onOpenChange={onOpenChange}>
      <SheetContent side="right" className="flex w-full flex-col gap-0 p-0 sm:max-w-[500px]">
        <div className="flex h-12 shrink-0 items-center justify-between border-b border-border/70 px-4">
          <div className="flex items-center gap-2">
            <BookOpen className="size-4 text-accent" aria-hidden="true" />
            <SheetTitle className="font-serif text-[15px] font-semibold">个人知识库</SheetTitle>
          </div>
          {overview && (
            <span className="font-mono text-[11px] tabular-nums text-muted-foreground">
              {overview.total_docs}/{overview.max_docs} 篇 · {formatBytes(overview.total_bytes)}
            </span>
          )}
        </div>

        {loading && !overview ? (
          <div className="flex flex-1 items-center justify-center gap-2 text-xs text-muted-foreground">
            <Loader2 className="size-4 animate-spin" aria-hidden="true" />
            <span>正在加载个人知识库…</span>
          </div>
        ) : (
          <Tabs defaultValue="manage" className="flex min-h-0 flex-1 flex-col">
            <div className="shrink-0 space-y-2 border-b border-border/70 px-4 py-2.5">
              <TabsList className="grid h-8 w-full grid-cols-2">
                <TabsTrigger value="manage" className="text-xs">
                  课程资料管理
                </TabsTrigger>
                <TabsTrigger value="search" className="text-xs">
                  混合检索预览
                </TabsTrigger>
              </TabsList>
              {overview && (
                <div className="space-y-1">
                  <div className="h-1.5 w-full overflow-hidden rounded-full bg-muted">
                    <div
                      className="h-full rounded-full bg-accent transition-all"
                      style={{ width: `${usagePct}%` }}
                    />
                  </div>
                  <p className="text-[11px] text-muted-foreground">
                    上传 PDF、Word、Markdown 或代码笔记后，Tutor 与 Explorer 可在所有会话中自动检索。
                  </p>
                </div>
              )}
            </div>

            <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain thin-scrollbar">
              <TabsContent value="manage" className="m-0 space-y-4 p-4">
                <form onSubmit={handleCreateCollection} className="space-y-2 rounded-xl border border-border/80 bg-card/50 p-3">
                  <div className="flex items-center gap-1.5 text-xs font-medium text-foreground">
                    <FolderPlus className="size-3.5 text-accent" aria-hidden="true" />
                    <span>新建课程 / 专题集合</span>
                  </div>
                  <div className="flex gap-2">
                    <Input
                      value={newName}
                      onChange={(e) => setNewName(e.target.value)}
                      placeholder="例如：操作系统 408 / 分布式论文…"
                      maxLength={120}
                      className="h-8 border-input text-xs"
                    />
                    <Button type="submit" size="sm" disabled={creating || !newName.trim()} className="h-8 shrink-0 px-3 text-xs">
                      {creating ? <Loader2 className="size-3.5 animate-spin" /> : "创建"}
                    </Button>
                  </div>
                  <Input
                    value={newDesc}
                    onChange={(e) => setNewDesc(e.target.value)}
                    placeholder="可选说明（如教材版本、学期范围）"
                    maxLength={500}
                    className="h-8 border-input text-xs"
                  />
                </form>

                {overview && overview.collections.length > 0 ? (
                  <div className="space-y-2">
                    <div className="text-xs font-medium text-muted-foreground">已建集合</div>
                    <div className="flex flex-wrap gap-1.5">
                      {overview.collections.map((col) => {
                        const active = col.id === selectedId;
                        return (
                          <div
                            key={col.id}
                            className={cn(
                              "inline-flex items-center gap-1 rounded-lg border px-2.5 py-1.5 text-xs transition-colors",
                              active
                                ? "border-accent bg-accent-soft font-medium text-foreground"
                                : "border-border bg-card text-muted-foreground hover:text-foreground",
                            )}
                          >
                            <button
                              type="button"
                              onClick={() => setSelectedId(col.id)}
                              className="max-w-[180px] truncate text-left"
                            >
                              {col.name} ({col.doc_count})
                            </button>
                            <button
                              type="button"
                              aria-label={`删除知识库 ${col.name}`}
                              onClick={() => void handleDeleteCollection(col)}
                              className="ml-1 text-muted-foreground hover:text-destructive"
                            >
                              <Trash2 className="size-3" aria-hidden="true" />
                            </button>
                          </div>
                        );
                      })}
                    </div>
                  </div>
                ) : (
                  <div className="rounded-xl border border-dashed border-border p-6 text-center text-xs text-muted-foreground">
                    还没有个人知识库集合，先在上方创建一个课程或专题集合吧。
                  </div>
                )}

                {selectedCollection && (
                  <div className="space-y-3 border-t border-border/70 pt-3">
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
                      <input
                        ref={fileInputRef}
                        type="file"
                        multiple
                        accept={ACCEPTED_DOCS}
                        onChange={(e) => void handleUploadFiles(e)}
                        className="hidden"
                      />
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        disabled={uploading}
                        onClick={() => fileInputRef.current?.click()}
                        className="h-8 shrink-0 gap-1.5 text-xs"
                      >
                        {uploading ? (
                          <Loader2 className="size-3.5 animate-spin" aria-hidden="true" />
                        ) : (
                          <Upload className="size-3.5" aria-hidden="true" />
                        )}
                        <span>{uploading ? "解析索引中…" : "上传文档"}</span>
                      </Button>
                    </div>

                    {loadingDocs ? (
                      <div className="flex items-center justify-center gap-2 py-6 text-xs text-muted-foreground">
                        <Loader2 className="size-3.5 animate-spin" aria-hidden="true" />
                        <span>加载文档列表…</span>
                      </div>
                    ) : documents.length === 0 ? (
                      <div className="rounded-xl border border-dashed border-border p-5 text-center text-xs text-muted-foreground">
                        暂无文档，点击「上传文档」导入 PDF、Word、Markdown 或代码笔记。
                      </div>
                    ) : (
                      <ul className="space-y-2">
                        {documents.map((doc) => (
                          <li
                            key={doc.id}
                            className="flex items-start justify-between gap-2 rounded-xl border border-border/80 bg-card p-2.5 text-xs"
                          >
                            <div className="flex min-w-0 items-start gap-2">
                              <FileText className="mt-0.5 size-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
                              <div className="min-w-0">
                                <div className="truncate font-medium text-foreground">{doc.filename}</div>
                                <div className="mt-0.5 flex flex-wrap items-center gap-2 text-[11px] text-muted-foreground">
                                  <span>{formatBytes(doc.size)}</span>
                                  {doc.status === "ready" ? (
                                    <span className="inline-flex items-center gap-1 text-emerald-600 dark:text-emerald-400">
                                      <CheckCircle2 className="size-3" aria-hidden="true" />
                                      已索引 {doc.chunk_count} 段
                                    </span>
                                  ) : doc.status === "failed" ? (
                                    <span className="inline-flex items-center gap-1 text-destructive">
                                      <CircleAlert className="size-3" aria-hidden="true" />
                                      {doc.error || "索引失败"}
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
                            <button
                              type="button"
                              aria-label={`删除文档 ${doc.filename}`}
                              onClick={() => void handleDeleteDoc(doc)}
                              className="shrink-0 rounded-md p-1 text-muted-foreground hover:bg-muted hover:text-destructive"
                            >
                              <Trash2 className="size-3.5" aria-hidden="true" />
                            </button>
                          </li>
                        ))}
                      </ul>
                    )}
                  </div>
                )}
              </TabsContent>

              <TabsContent value="search" className="m-0 space-y-3 p-4">
                <form onSubmit={handleSearch} className="flex gap-2">
                  <Input
                    value={searchQuery}
                    onChange={(e) => setSearchQuery(e.target.value)}
                    placeholder="输入关键词或问题测试个人知识库召回…"
                    maxLength={200}
                    className="h-8 border-input text-xs"
                  />
                  <Button type="submit" size="sm" disabled={searching || !searchQuery.trim()} className="h-8 shrink-0 gap-1.5 text-xs">
                    {searching ? (
                      <Loader2 className="size-3.5 animate-spin" aria-hidden="true" />
                    ) : (
                      <Search className="size-3.5" aria-hidden="true" />
                    )}
                    <span>检索</span>
                  </Button>
                </form>

                {hits === null ? (
                  <div className="rounded-xl border border-dashed border-border p-6 text-center text-xs text-muted-foreground">
                    输入概念、公式或课程术语，验证上传资料是否已成功进入混合检索索引。
                  </div>
                ) : hits.length === 0 ? (
                  <div className="rounded-xl border border-dashed border-border p-6 text-center text-xs text-muted-foreground">
                    未命中相关片段，请确认已上传文档或换用其他关键词。
                  </div>
                ) : (
                  <ul className="space-y-2.5">
                    {hits.map((hit, idx) => (
                      <li
                        key={`${hit.document_id}-${idx}`}
                        className="space-y-1.5 rounded-xl border border-border/80 bg-card p-3 text-xs"
                      >
                        <div className="flex items-center justify-between gap-2">
                          <span className="truncate font-medium text-foreground">
                            {hit.filename}
                            {hit.heading ? ` · ${hit.heading}` : ""}
                          </span>
                          <span className="shrink-0 rounded border border-border bg-muted/60 px-1.5 py-0.5 text-[10.5px] text-muted-foreground">
                            {hit.collection_name}
                          </span>
                        </div>
                        <p className="line-clamp-5 whitespace-pre-wrap leading-relaxed text-muted-foreground">
                          {hit.body}
                        </p>
                      </li>
                    ))}
                  </ul>
                )}
              </TabsContent>
            </div>
          </Tabs>
        )}
      </SheetContent>
    </Sheet>
  );
}
