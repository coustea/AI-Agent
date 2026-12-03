import { cn } from "@/lib/utils";

interface BrandMarkProps {
  className?: string;
}

/** 展卷书页几何印记，单色矢量渲染，适配明暗双主题 */
export function BrandMark({ className }: BrandMarkProps) {
  return (
    <svg
      viewBox="0 0 24 24"
      fill="none"
      aria-hidden="true"
      className={cn("size-4 shrink-0", className)}
    >
      <path
        d="M4.5 6.2C4.5 5.1 5.4 4.2 6.5 4.2H10.5C11.33 4.2 12 4.87 12 5.7V19.2C11.15 18.2 9.85 17.6 8.3 17.6H5.5C4.95 17.6 4.5 17.15 4.5 16.6V6.2Z"
        stroke="currentColor"
        strokeWidth="1.75"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
      <path
        d="M19.5 6.2C19.5 5.1 18.6 4.2 17.5 4.2H13.5C12.67 4.2 12 4.87 12 5.7V19.2C12.85 18.2 14.15 17.6 15.7 17.6H18.5C19.05 17.6 19.5 17.15 19.5 16.6V6.2Z"
        stroke="currentColor"
        strokeWidth="1.75"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
    </svg>
  );
}
