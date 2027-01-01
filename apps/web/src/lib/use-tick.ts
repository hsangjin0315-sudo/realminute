// 경과 시간 표시용 1초 시계. on일 때만 돈다(일하지 않는 화면에서 다시 그리지 않게).
import { useEffect, useState } from "react";

export function useTick(on: boolean, ms = 1000): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!on) return;
    setNow(Date.now());
    const id = window.setInterval(() => setNow(Date.now()), ms);
    return () => window.clearInterval(id);
  }, [on, ms]);
  return now;
}
