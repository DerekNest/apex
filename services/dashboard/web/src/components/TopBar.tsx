import { Activity, Radio, Wifi, WifiOff } from "lucide-react";
import { useLiveSocket } from "../hooks/useLiveSocket";

const REGIME_COLORS: Record<string, string> = {
  quiet: "bg-positive/15 text-positive",
  transitional: "bg-yellow-500/15 text-yellow-400",
  volatile: "bg-negative/15 text-negative",
};

export function useTopBarSocket() {
  return useLiveSocket();
}

export default function TopBar({ socket }: { socket: ReturnType<typeof useLiveSocket> }) {
  const { connected, regimeLabel, lastMarketEvent } = socket;
  const regimeClass = regimeLabel ? REGIME_COLORS[regimeLabel] ?? "bg-gray-600/15 text-gray-300" : "bg-gray-700/30 text-gray-500";

  return (
    <header className="flex items-center justify-between border-b border-border bg-panel-alt px-4 py-2.5">
      <div className="flex items-center gap-3">
        <span className="text-sm font-semibold tracking-wide text-gray-100">APEX</span>
        <span className="text-xs text-gray-500">trading desk</span>
      </div>

      <div className="flex items-center gap-4 text-xs">
        <div className={`flex items-center gap-1.5 rounded px-2 py-1 ${regimeClass}`}>
          <Radio size={12} />
          <span className="font-medium uppercase">{regimeLabel ?? "regime unknown"}</span>
        </div>

        {lastMarketEvent && (
          <div className="flex items-center gap-1.5 text-gray-500">
            <Activity size={12} />
            <span>live feed active</span>
          </div>
        )}

        <div className={`flex items-center gap-1.5 ${connected ? "text-positive" : "text-negative"}`}>
          {connected ? <Wifi size={14} /> : <WifiOff size={14} />}
          <span>{connected ? "connected" : "reconnecting…"}</span>
        </div>
      </div>
    </header>
  );
}
