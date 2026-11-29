import { useEffect, useRef, useState } from "react";
import AVPlayer from "@libmedia/avplayer-ui";

import { PreviewStatus } from "@/components/workspace/previews/PreviewStatus";
import { authHeaders } from "@/lib/api";
import { getExtension } from "@/lib/files";
import type { PreviewableFile } from "@/types/api";

/** 由播放器处理容器与编码，按需加载 WASM 解码器，无需后端转码。 */
export default function MediaPreview({
  file,
  onDownload,
}: { file: PreviewableFile; onDownload?: () => void }) {
  const container = useRef<HTMLDivElement>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!container.current) return;
    let disposed = false;
    setError(null);
    // shortcut: WASM 解码器使用库默认的版本化 CDN，离线部署时需自托管资源。
    const player = new AVPlayer({
      container: container.current,
      ui: { hasFolder: false, hasHeader: false },
    });
    const showError = (reason: unknown) => {
      if (!disposed) setError(reason instanceof Error ? reason.message : String(reason));
    };
    player.on("error", showError);
    // 只向文件接口发送登录凭据；解码器由库按锁定版本加载。
    void player.load(new URL(file.download_url, window.location.href).href, {
      ext: getExtension(file.name).slice(1),
      http: { headers: authHeaders() },
    }).catch(showError);

    return () => {
      disposed = true;
      void player.destroy();
    };
  }, [file.download_url, file.name]);

  return (
    <div className="relative h-full w-full overflow-hidden rounded-xl border border-border bg-black">
      <div ref={container} className="h-full w-full" />
      {error && (
        <div className="absolute inset-0 bg-sidebar">
          <PreviewStatus kind="error" message={`音视频预览失败：${error}`} onDownload={onDownload} />
        </div>
      )}
    </div>
  );
}
