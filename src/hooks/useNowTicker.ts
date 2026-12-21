import { useEffect, useState } from "react";
import { useInterval } from "usehooks-ts";

/** 激活时按固定间隔返回当前时间戳，停用时归零，供流式计时器复用。 */
export function useNowTicker(active: boolean, intervalMs = 250): number | null {
  const [now, setNow] = useState<number | null>(null);

  useEffect(() => {
    setNow(active ? Date.now() : null);
  }, [active]);

  useInterval(() => setNow(Date.now()), active ? intervalMs : null);

  return now;
}
