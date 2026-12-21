import { useEffect, useState } from "react";
import { zodResolver } from "@hookform/resolvers/zod";
import { AlertCircle, Eye, EyeOff, Loader2, Moon, Sun } from "lucide-react";
import { useForm } from "react-hook-form";
import { z } from "zod";

import authHeroImg from "@/assets/auth-hero.jpg";
import { BrandMark } from "@/components/BrandMark";
import { Alert, AlertDescription } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { useTheme } from "@/hooks/useTheme";
import { useAuthStore } from "@/stores/authStore";

type Mode = "login" | "register";

const loginSchema = z.object({
  email: z.string().trim().email("请输入有效的邮箱地址，例如 you@example.com"),
  password: z.string().min(1, "请输入密码").max(80, "密码最多 80 位字符"),
});

const registerSchema = z.object({
  username: z.string().trim().min(2, "用户名需为 2–50 个字符").max(50, "用户名需为 2–50 个字符"),
  email: z.string().trim().email("请输入有效的邮箱地址，例如 you@example.com"),
  password: z.string().min(6, "密码至少需要 6 位字符").max(80, "密码最多 80 位字符"),
});

type AuthFormValues = {
  username?: string;
  email: string;
  password: string;
};

function FieldError({ id, message }: { id: string; message?: string }) {
  if (!message) return null;
  return (
    <p id={id} className="flex items-center gap-1.5 text-xs text-destructive">
      <AlertCircle className="size-3.5 shrink-0" aria-hidden="true" />
      <span>{message}</span>
    </p>
  );
}

export function AuthView() {
  const login = useAuthStore((s) => s.login);
  const registerAccount = useAuthStore((s) => s.register);
  const { isDark, setTheme } = useTheme();
  const [mode, setMode] = useState<Mode>("login");
  const [showPassword, setShowPassword] = useState(false);
  const [submitError, setSubmitError] = useState<string | null>(null);

  const {
    register,
    handleSubmit,
    reset,
    formState: { errors, isSubmitting },
  } = useForm<AuthFormValues>({
    resolver: zodResolver(mode === "login" ? loginSchema : registerSchema),
    defaultValues: { username: "", email: "", password: "" },
    mode: "onBlur",
  });

  useEffect(() => {
    setSubmitError(null);
    reset(undefined, { keepValues: true, keepErrors: false, keepTouched: false });
  }, [mode, reset]);

  const onSubmit = async (values: AuthFormValues) => {
    setSubmitError(null);
    try {
      if (mode === "login") {
        await login(values.email.trim(), values.password);
      } else {
        await registerAccount((values.username ?? "").trim(), values.email.trim(), values.password);
      }
    } catch (err) {
      setSubmitError(err instanceof Error ? err.message : "认证失败，请重试");
    }
  };

  return (
    <main className="grid h-dvh w-full overflow-y-auto bg-background text-foreground lg:grid-cols-[minmax(0,1fr)_minmax(0,1.08fr)] lg:overflow-hidden thin-scrollbar">
      {/* 左栏：Claude 风格暖白认证区 */}
      <section className="flex min-h-dvh flex-col justify-between px-6 py-6 sm:px-10 lg:min-h-0 lg:overflow-y-auto lg:px-14 lg:py-8 thin-scrollbar">
        <header className="flex items-center justify-between">
          <div className="flex items-center gap-2.5">
            <span className="flex size-8 items-center justify-center rounded-xl bg-accent-soft text-primary ring-1 ring-primary/20">
              <BrandMark className="size-4.5" />
            </span>
            <span
              translate="no"
              className="font-serif text-[20px] font-medium tracking-[-0.02em] text-foreground"
            >
              Mentorly
            </span>
          </div>

          <Tooltip>
            <TooltipTrigger asChild>
              <Button
                type="button"
                variant="ghost"
                size="icon-sm"
                aria-label={isDark ? "切换到浅色模式" : "切换到深色模式"}
                onClick={() => setTheme(isDark ? "light" : "dark")}
                className="text-muted-foreground hover:text-foreground"
              >
                {isDark ? (
                  <Sun className="size-4" aria-hidden="true" />
                ) : (
                  <Moon className="size-4" aria-hidden="true" />
                )}
              </Button>
            </TooltipTrigger>
            <TooltipContent>{isDark ? "切换到浅色模式" : "切换到深色模式"}</TooltipContent>
          </Tooltip>
        </header>

        <div className="mx-auto my-auto w-full max-w-[388px] py-8">
          <div className="mb-7 space-y-2">
            <h1 className="font-serif text-[30px] leading-[1.18] font-normal tracking-[-0.025em] text-foreground sm:text-[34px]">
              {mode === "login" ? "沉心思考，持续精进" : "开启你的私人研习工作台"}
            </h1>
            <p className="text-[13.5px] leading-relaxed text-muted-foreground">
              {mode === "login"
                ? "登录 Mentorly，延续多智能体对话、知识库与图解研习。"
                : "创建账号，自动建立你的学习画像与专属个人知识库。"}
            </p>
          </div>

          <Tabs value={mode} onValueChange={(next) => setMode(next as Mode)}>
            <TabsList className="mb-6 grid w-full grid-cols-2">
              <TabsTrigger value="login">登录</TabsTrigger>
              <TabsTrigger value="register">注册</TabsTrigger>
            </TabsList>

            <TabsContent value={mode} forceMount>
              <form
                onSubmit={(e) => void handleSubmit(onSubmit)(e)}
                noValidate
                aria-label={mode === "login" ? "登录表单" : "注册表单"}
                className="space-y-4"
              >
                {mode === "register" && (
                  <div className="space-y-1.5">
                    <Label htmlFor="auth-username">
                      用户名 <span aria-hidden="true">*</span>
                    </Label>
                    <Input
                      id="auth-username"
                      type="text"
                      autoComplete="username"
                      autoCorrect="off"
                      autoCapitalize="none"
                      spellCheck={false}
                      enterKeyHint="next"
                      aria-invalid={errors.username ? "true" : "false"}
                      aria-describedby={
                        errors.username
                          ? "auth-username-hint auth-username-err"
                          : "auth-username-hint"
                      }
                      placeholder="例如：林知行…"
                      className="h-10 bg-card"
                      {...register("username", {
                        onChange: () => {
                          if (submitError) setSubmitError(null);
                        },
                      })}
                    />
                    <p id="auth-username-hint" className="text-[11.5px] text-muted-foreground">
                      2–50 个字符，将显示在个人资料与工作区
                    </p>
                    <FieldError id="auth-username-err" message={errors.username?.message} />
                  </div>
                )}

                <div className="space-y-1.5">
                  <Label htmlFor="auth-email">
                    邮箱 <span aria-hidden="true">*</span>
                  </Label>
                  <Input
                    id="auth-email"
                    type="email"
                    autoComplete={mode === "login" ? "username" : "email"}
                    autoCorrect="off"
                    autoCapitalize="none"
                    spellCheck={false}
                    enterKeyHint="next"
                    aria-invalid={errors.email ? "true" : "false"}
                    aria-describedby={errors.email ? "auth-email-err" : undefined}
                    placeholder="you@example.com"
                    className="h-10 bg-card"
                    {...register("email", {
                      onChange: () => {
                        if (submitError) setSubmitError(null);
                      },
                    })}
                  />
                  <FieldError id="auth-email-err" message={errors.email?.message} />
                </div>

                <div className="space-y-1.5">
                  <Label htmlFor="auth-password">
                    密码 <span aria-hidden="true">*</span>
                  </Label>
                  <div className="relative">
                    <Input
                      id="auth-password"
                      type={showPassword ? "text" : "password"}
                      autoComplete={mode === "login" ? "current-password" : "new-password"}
                      enterKeyHint="done"
                      aria-invalid={errors.password ? "true" : "false"}
                      aria-describedby={
                        [
                          mode === "register" ? "auth-password-hint" : "",
                          errors.password ? "auth-password-err" : "",
                        ]
                          .filter(Boolean)
                          .join(" ") || undefined
                      }
                      placeholder={mode === "login" ? "输入登录密码…" : "设置登录密码…"}
                      className="h-10 bg-card pr-10"
                      {...register("password", {
                        onChange: () => {
                          if (submitError) setSubmitError(null);
                        },
                      })}
                    />
                    <Button
                      type="button"
                      variant="ghost"
                      size="icon-sm"
                      aria-pressed={showPassword}
                      aria-label={showPassword ? "隐藏密码" : "显示密码"}
                      onClick={() => setShowPassword((v) => !v)}
                      className="absolute inset-y-1 right-1 size-8 text-muted-foreground hover:bg-transparent hover:text-foreground"
                    >
                      {showPassword ? (
                        <EyeOff className="size-4" aria-hidden="true" />
                      ) : (
                        <Eye className="size-4" aria-hidden="true" />
                      )}
                    </Button>
                  </div>
                  {mode === "register" && (
                    <p id="auth-password-hint" className="text-[11.5px] text-muted-foreground">
                      至少 6 位字符，最多 80 位
                    </p>
                  )}
                  <FieldError id="auth-password-err" message={errors.password?.message} />
                </div>

                {submitError && (
                  <Alert variant="destructive">
                    <AlertCircle aria-hidden="true" />
                    <AlertDescription>{submitError}</AlertDescription>
                  </Alert>
                )}

                <Button type="submit" disabled={isSubmitting} className="mt-1 h-10 w-full rounded-xl">
                  {isSubmitting && (
                    <Loader2 className="mr-1.5 size-4 animate-spin" aria-hidden="true" />
                  )}
                  {isSubmitting
                    ? mode === "login"
                      ? "正在登录…"
                      : "正在创建…"
                    : mode === "login"
                      ? "进入工作台"
                      : "创建账号并登录"}
                </Button>
              </form>
            </TabsContent>
          </Tabs>
        </div>

        <footer className="flex flex-wrap items-center justify-between gap-2 text-xs text-muted-foreground">
          <span>多智能体协同 · 个人知识库 · 沙箱交付</span>
          <span translate="no" className="font-mono text-[11px]">
            Mentorly Workspace
          </span>
        </footer>
      </section>

      {/* 右栏：全出血暖调编辑插画背景图 */}
      <aside
        aria-label="研习工作台视觉画廊"
        className="relative hidden p-4 pl-0 lg:flex"
      >
        <div className="relative flex size-full overflow-hidden rounded-3xl bg-sidebar shadow-card ring-1 ring-black/[0.06] dark:ring-white/[0.08]">
          <img
            src={authHeroImg}
            alt="阳光映照的极简研习书房艺术插画"
            className="absolute inset-0 size-full object-cover object-center"
          />
          <div
            aria-hidden="true"
            className="absolute inset-0 bg-gradient-to-t from-[#191613]/75 via-[#191613]/15 to-transparent"
          />
          <div className="relative mt-auto w-full p-8 xl:p-10">
            <div className="max-w-md space-y-2.5 text-[#FAF9F5]">
              <p className="font-serif text-[26px] leading-[1.28] font-normal tracking-[-0.015em] drop-shadow-xs xl:text-[30px]">
                让每一次追问，都化作清晰可验证的知识图谱与交互图解。
              </p>
              <p className="text-[13px] leading-relaxed text-[#FAF9F5]/80">
                Tutor、Explorer 与 Worker 协同工作，结合你的课程资料与实时沙箱，直接产出笔记、交互演示与教学课件。
              </p>
            </div>
          </div>
        </div>
      </aside>
    </main>
  );
}
