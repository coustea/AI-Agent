import { useEffect, useState } from "react";

/** 激活时按固定间隔返回当前时间戳，停用时归零，供流式计时器复用。 */
export function useNowTicker(active: boolean, intervalMs = 250): number | null {
  const [now, setNow] = useState<number | null>(null);

  useEffect(() => {
    if (!active) {
      setNow(null);
      return;
    }
    setNow(Date.now());
    const id = window.setInterval(() => setNow(Date.now()), intervalMs);
    return () => window.clearInterval(id);
  }, [active, intervalMs]);

  return now;
}
