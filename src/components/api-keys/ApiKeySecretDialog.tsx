// ApiKeySecretDialog.tsx 展示注册成功时一次性返回的默认 API Key 明文，关闭后不再保留。
import { Button } from "@/components/ui/button";
import { CopyButton } from "@/components/chat/CopyButton";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";

interface ApiKeySecretDialogProps {
  open: boolean;
  secret: string;
  onOpenChange: (open: boolean) => void;
}

/**
 * 注册成功后一次性展示默认 API Key 明文；复用 CopyButton 处理复制失败与读屏提示。
 * 组件本身不持久化明文，关闭弹窗后由上层清空内存状态。
 */
export function ApiKeySecretDialog({
  open,
  secret,
  onOpenChange,
}: ApiKeySecretDialogProps) {
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>你的默认 API Key 已生成</DialogTitle>
          <DialogDescription>
            注册时已为你的账户创建默认 API Key。请妥善保管，切勿泄露；关闭后不再展示。
          </DialogDescription>
        </DialogHeader>
        <div className="flex items-center gap-2 rounded-xl border border-border bg-muted/60 p-3">
          <code className="min-w-0 flex-1 overflow-x-auto whitespace-nowrap text-xs font-medium">
            {secret}
          </code>
          <CopyButton text={secret} label="复制" />
        </div>
        <DialogFooter>
          <Button type="button" onClick={() => onOpenChange(false)}>我已保存</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
