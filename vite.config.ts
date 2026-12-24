import path from "node:path";
import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { fileViewerRenderers } from "@file-viewer/vite-plugin";
import { viteStaticCopy } from "vite-plugin-static-copy";
import { defineConfig } from "vite";

const apiTarget = process.env.VITE_API_TARGET || "http://127.0.0.1:9999";

export default defineConfig({
  plugins: [
    react(),
    tailwindcss(),
    // 仅部署 Office 所需的 Worker 与静态资源，运行时不依赖公共 CDN。
    fileViewerRenderers({
      formats: ["doc", "docx", "ppt", "pptx", "xls", "xlsx", "odt", "rtf", "ods", "odp", "csv", "tsv"],
      inject: false,
      copyAssets: true,
    }),
    // libmedia 的异步模块需与播放器入口同目录，避免生产构建后出现 404。
    viteStaticCopy({
      targets: [{
        src: "node_modules/@libmedia/avplayer-ui/dist/esm/[0-9]*.avplayer.js",
        dest: "assets",
        rename: { stripBase: true },
      }],
    }),
  ],
  optimizeDeps: {
    // 保留库自身的模块地址，开发时异步解码模块才能从同目录加载。
    exclude: ["@libmedia/avplayer-ui"],
  },
  resolve: {
    alias: {
      "@": path.resolve(__dirname, "./src"),
    },
  },
  build: {
    rollupOptions: {
      output: {
        // 将稳定基础库拆分为独立长效缓存分包（锚定 node_modules/ 避免误伤子目录），不合并 Shiki / Mermaid 等按需语言包。
        manualChunks(id) {
          if (id.includes("vite/preload-helper")) {
            return "vendor-react";
          }
          if (!id.includes("node_modules/")) return undefined;
          if (
            id.includes("node_modules/react/") ||
            id.includes("node_modules/react-dom/") ||
            id.includes("node_modules/scheduler/")
          ) {
            return "vendor-react";
          }
          if (id.includes("node_modules/@radix-ui/")) {
            return "vendor-radix";
          }
          if (id.includes("node_modules/katex/")) {
            return "vendor-katex";
          }
          if (id.includes("node_modules/lucide-react/")) {
            return "vendor-icons";
          }
          return undefined;
        },
      },
    },
  },
  server: {
    host: true,
    port: 5173,
    proxy: {
      "/api": {
        target: apiTarget,
        changeOrigin: true,
      },
      "/healthz": {
        target: apiTarget,
        changeOrigin: true,
      },
      "/readyz": {
        target: apiTarget,
        changeOrigin: true,
      },
    },
    watch: {
      ignored: ["**/server/**"],
    },
  },
});
