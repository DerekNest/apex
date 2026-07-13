import { useStrategies } from "../api/queries";

const STATUS_STYLE: Record<string, string> = {
  live: "bg-positive/15 text-positive border-positive/30",
  shadow: "bg-yellow-500/15 text-yellow-400 border-yellow-500/30",
  benched: "bg-negative/15 text-negative border-negative/30",
  validating: "bg-blue-500/15 text-blue-400 border-blue-500/30",
  candidate: "bg-gray-600/15 text-gray-400 border-gray-600/30",
};

export default function StrategyPanel() {
  const { data: strategies, isLoading } = useStrategies();

  return (
    <div className="flex flex-col gap-2 rounded border border-border bg-panel-alt p-3">
      <h2 className="text-xs font-semibold uppercase tracking-wide text-gray-400">Strategies</h2>

      {isLoading && <div className="py-4 text-center text-xs text-gray-500">Loading…</div>}
      {!isLoading && strategies?.length === 0 && <div className="py-4 text-center text-xs text-gray-500">No strategies registered</div>}

      <div className="flex flex-col gap-2">
        {strategies?.map((s) => (
          <div key={s.strategy_id} className="rounded border border-border/60 p-2">
            <div className="flex items-center justify-between">
              <span className="text-sm font-medium text-gray-100">{s.strategy_id}</span>
              <span className={`rounded border px-1.5 py-0.5 text-[10px] uppercase ${STATUS_STYLE[s.status] ?? ""}`}>{s.status}</span>
            </div>

            {s.latest_metric ? (
              <div className="mt-1 flex items-center justify-between text-[11px] text-gray-400">
                <span>
                  {s.latest_metric.metric_type} ={" "}
                  <span className={s.latest_metric.passed ? "text-positive" : "text-negative"}>{s.latest_metric.value.toFixed(3)}</span>
                  <span className="text-gray-600"> / thr {s.latest_metric.threshold.toFixed(3)}</span>
                </span>
              </div>
            ) : (
              <div className="mt-1 text-[11px] text-gray-600">no validation results yet</div>
            )}

            <div className="mt-1 flex gap-3 text-[10px] text-gray-600">
              <span>
                fails {s.consecutive_failures}/{s.demotion_threshold}
              </span>
              <span>
                passes {s.consecutive_passes}/{s.promotion_threshold}
              </span>
            </div>
          </div>
        ))}
      </div>
    </div>
  );
}
