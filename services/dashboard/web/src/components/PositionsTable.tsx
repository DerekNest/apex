import { usePositions, usePositionsSummary } from "../api/queries";
import StatCard from "./StatCard";

function fmtPnl(value: number): string {
  const sign = value >= 0 ? "+" : "";
  return `${sign}${value.toFixed(2)}`;
}

export default function PositionsTable() {
  const { data: positions, isLoading } = usePositions();
  const { data: summary } = usePositionsSummary();

  return (
    <div className="flex flex-col gap-3 rounded border border-border bg-panel-alt p-3">
      <div className="flex items-center justify-between">
        <h2 className="text-xs font-semibold uppercase tracking-wide text-gray-400">Positions</h2>
        {summary && (
          <div className="grid grid-cols-4 gap-2">
            <StatCard label="Open" value={String(summary.open_count)} />
            <StatCard label="Closed" value={String(summary.closed_count)} />
            <StatCard
              label="Unrealized"
              value={fmtPnl(summary.total_unrealized_pnl)}
              tone={summary.total_unrealized_pnl >= 0 ? "positive" : "negative"}
            />
            <StatCard
              label="Realized"
              value={fmtPnl(summary.total_realized_pnl)}
              tone={summary.total_realized_pnl >= 0 ? "positive" : "negative"}
            />
          </div>
        )}
      </div>

      <table className="w-full text-left text-xs">
        <thead>
          <tr className="border-b border-border text-gray-500">
            <th className="py-1.5 font-medium">Strategy</th>
            <th className="py-1.5 font-medium">Legs</th>
            <th className="py-1.5 font-medium">Status</th>
            <th className="py-1.5 font-medium">Sizing</th>
            <th className="py-1.5 text-right font-medium">Unrealized</th>
            <th className="py-1.5 text-right font-medium">Realized</th>
            <th className="py-1.5 font-medium">Opened</th>
          </tr>
        </thead>
        <tbody>
          {isLoading && (
            <tr>
              <td colSpan={7} className="py-4 text-center text-gray-500">
                Loading positions…
              </td>
            </tr>
          )}
          {!isLoading && positions?.length === 0 && (
            <tr>
              <td colSpan={7} className="py-4 text-center text-gray-500">
                No positions
              </td>
            </tr>
          )}
          {positions?.map((p) => (
            <tr key={p.position_id} className="border-b border-border/50 text-gray-200">
              <td className="py-1.5 font-medium">{p.strategy_id}</td>
              <td className="py-1.5 text-gray-400">{p.legs.map((l) => l.instrument.symbol).join(" / ") || "—"}</td>
              <td className="py-1.5">
                <span
                  className={`rounded px-1.5 py-0.5 text-[10px] uppercase ${
                    p.status === "open"
                      ? "bg-positive/15 text-positive"
                      : p.status === "reduce_only"
                        ? "bg-yellow-500/15 text-yellow-400"
                        : "bg-gray-600/20 text-gray-400"
                  }`}
                >
                  {p.status.replace("_", " ")}
                </span>
              </td>
              <td className="py-1.5 text-gray-400">{p.sizing_method}</td>
              <td className={`py-1.5 text-right tabular-nums ${p.unrealized_pnl >= 0 ? "text-positive" : "text-negative"}`}>
                {fmtPnl(p.unrealized_pnl)}
              </td>
              <td className={`py-1.5 text-right tabular-nums ${p.realized_pnl >= 0 ? "text-positive" : "text-negative"}`}>
                {fmtPnl(p.realized_pnl)}
              </td>
              <td className="py-1.5 text-gray-500">{new Date(p.opened_at).toLocaleString()}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
