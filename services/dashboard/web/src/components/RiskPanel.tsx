import { useRiskLimits } from "../api/queries";

function barColor(pct: number): string {
  if (pct >= 90) return "bg-negative";
  if (pct >= 70) return "bg-yellow-500";
  return "bg-positive";
}

export default function RiskPanel() {
  const { data: limits, isLoading } = useRiskLimits();

  return (
    <div className="flex flex-col gap-2 rounded border border-border bg-panel-alt p-3">
      <h2 className="text-xs font-semibold uppercase tracking-wide text-gray-400">Risk Utilization</h2>

      {isLoading && <div className="py-4 text-center text-xs text-gray-500">Loading…</div>}
      {!isLoading && limits?.length === 0 && <div className="py-4 text-center text-xs text-gray-500">No risk limits configured</div>}

      <div className="flex flex-col gap-2">
        {limits?.map((limit) => {
          const pct = Math.min(100, Math.max(0, limit.utilization_pct));
          return (
            <div key={limit.limit_id}>
              <div className="flex items-center justify-between text-[11px]">
                <span className="text-gray-300">
                  {limit.scope}
                  <span className="text-gray-600">:{limit.scope_key}</span>
                </span>
                <span className="tabular-nums text-gray-400">
                  {limit.current_utilization.toFixed(2)} / {limit.threshold.toFixed(2)} ({pct.toFixed(0)}%)
                </span>
              </div>
              <div className="mt-0.5 h-1.5 w-full overflow-hidden rounded bg-panel">
                <div className={`h-full ${barColor(pct)}`} style={{ width: `${pct}%` }} />
              </div>
            </div>
          );
        })}
      </div>
    </div>
  );
}
