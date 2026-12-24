// errors.test.ts 覆盖基于 error_code 的运行错误展示与 HTTP/网络异常中文映射。
import { describe, expect, it } from "vitest";

import { ApiError } from "@/lib/api";
import { describeRunError, formatRunToastError, formatUserError } from "@/lib/errors";

describe("error presentation helpers", () => {
  it("maps backend error_code directly without regex guessing", () => {
    const rate = describeRunError("rate_limit", "模型当前请求过多，正在限流，请稍等片刻后继续或切换其他模型");
    expect(rate.title).toBe("模型正在限流");
    expect(rate.tag).toBe("请求过多");
    expect(rate.tone).toBe("warning");
    expect(rate.description).toContain("限流");

    const limit = describeRunError("call_limit", "已达到本轮 200 次模型调用上限，已有文件已保留在工作区");
    expect(limit.title).toBe("已达到本轮执行上限");
    expect(limit.description).toContain("200");

    const fallback = describeRunError("unknown_code", "non-chinese raw error");
    expect(fallback.title).toBe("回答生成中断");
    expect(fallback.tag).toBe("运行失败");
    expect(fallback.tone).toBe("destructive");
    expect(fallback.description).not.toContain("non-chinese");
  });

  it("formats ApiError, network errors, and plain errors into readable Chinese", () => {
    expect(formatUserError(new ApiError(409, 40900, "邮箱已被注册", "req-1"))).toBe("邮箱已被注册");
    expect(formatUserError(new ApiError(502, 50200, "Bad Gateway", "req-2"))).toBe("服务暂时不可用，请稍后重试");
    expect(formatUserError(new TypeError("Failed to fetch"))).toBe("网络连接失败，请检查网络或服务状态后重试");
    expect(formatUserError(new Error("Unexpected token < in JSON"), "加载失败")).toBe("加载失败");
  });

  it("builds concise background run failure toast messages from error_code", () => {
    expect(formatRunToastError("rate_limit", "Raft 讲解")).toBe("「Raft 讲解」模型正在限流");
    expect(formatRunToastError("unknown_code")).toBe("回答生成中断");
  });
});
