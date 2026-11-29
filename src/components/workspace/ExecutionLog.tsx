import { useEffect, useState } from "react";

import { api } from "@/lib/api";
import type { CommandExecution } from "@/types/api";

const labels: Record<string, string> = {
  running: "执行中", completed: "已完成", failed: "执行失败", cancelled: "已取消",
  timed_out: "执行超时", interrupted: "已中断",
};

export function ExecutionLog({ executions }: { executions: CommandExecution[] }) {
  const [selected, setSelected] = useState<string | null>(null);
  const [output, setOutput] = useState("");
  const [status, setStatus] = useState("");
  const [elapsed, setElapsed] = useState(0);
  const [error, setError] = useState("");

  useEffect(() => {
    setOutput("");
    setError("");
    if (!selected) return;
    const ctrl = new AbortController();
    let offset = 0;
    let background = false;
    let timer: ReturnType<typeof setTimeout>;
    const read = async () => {
      try {
        const data = await api.executionLogs(selected, offset, ctrl.signal, background);
        if (ctrl.signal.aborted) return;
        background = true;
        const hasOutput = data.offset > offset;
        offset = data.offset;
        setOutput((prev) => (prev + data.output).slice(-65536));
        setStatus(data.status);
        setElapsed(data.elapsed_ms);
        if (data.status === "running" || hasOutput) timer = setTimeout(() => void read(), hasOutput ? 100 : 1000);
      } catch (err) {
        if (!ctrl.signal.aborted) setError(err instanceof Error ? err.message : "读取日志失败");
      }
    };
    void read();
    return () => { ctrl.abort(); clearTimeout(timer); };
  }, [selected]);

  useEffect(() => {
    if (!executions.some((item) => item.id === selected)) setSelected(null);
  }, [executions, selected]);

  if (!executions.length) return null;
  return (
    <section aria-label="命令执行日志" className="mb-4 space-y-2 text-xs">
      <h3 className="font-medium">命令执行 · {executions.length}</h3>
      {executions.map((item) => (
        <button key={item.id} type="button" aria-expanded={selected === item.id}
          onClick={() => setSelected(selected === item.id ? null : item.id)}
          className="block w-full rounded-lg border border-border p-2 text-left">
          <code className="line-clamp-2 break-all">{item.command}</code>
          <span className="mt-1 block text-muted-foreground">
            {item.status === "running" ? "执行中 · 可关闭页面后返回" : labels[item.status]}
            {item.elapsed_ms ? ` · ${(item.elapsed_ms / 1000).toFixed(1)} 秒` : ""} · 查看日志
          </span>
        </button>
      ))}
      {selected && <div role="log" aria-label="命令输出" className="rounded-lg bg-muted p-2">
        <p className="mb-2 text-muted-foreground">{labels[status] ?? "读取中"} · {(elapsed / 1000).toFixed(1)} 秒 · 显示最近 64K 字符</p>
        {error && <p role="alert" className="text-destructive">{error}</p>}
        <pre className="max-h-64 overflow-auto whitespace-pre-wrap break-all">{output || "等待命令输出…"}</pre>
      </div>}
    </section>
  );
}
