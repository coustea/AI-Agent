import { createCodePlugin } from "@streamdown/code";

/** 全局共享 Shiki 双主题配置与高亮实例，供 Streamdown 代码块与图解源码视图共用。 */
export const CODE_HIGHLIGHT_THEMES: ["github-light", "github-dark"] = [
  "github-light",
  "github-dark",
];

export const sharedCodePlugin = createCodePlugin({
  themes: CODE_HIGHLIGHT_THEMES,
});
