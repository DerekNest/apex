import { useSignalFeed } from "../api/queries";

export default function SignalFeed() {
  const { data: signals, isLoading } = useSignalFeed();

  return (
    <div className="flex flex-col gap-2 rounded border border-border bg-panel-alt p-3">
      <h2 className="text-xs font-semibold uppercase tracking-wide text-gray-400">Signal Feed</h2>

      {isLoading && <div className="py-4 text-center text-xs text-gray-500">Loading…</div>}
      {!isLoading && signals?.length === 0 && <div className="py-4 text-center text-xs text-gray-500">No signals yet</div>}

      <div className="flex max-h-96 flex-col gap-1 overflow-y-auto">
        {signals?.map((s) => (
          <div key={s.signal_id} className="flex items-center justify-between border-b border-border/40 py-1 text-[11px]">
            <div className="flex flex-col">
              <span className="font-medium text-gray-200">{s.strategy_id}</span>
              <span className="text-gray-500">{s.legs.map((l) => l.instrument.symbol).join(" / ")}</span>
            </div>
            <div className="flex flex-col items-end">
              <span className="tabular-nums text-gray-300">conf {(s.confidence * 100).toFixed(0)}%</span>
              <span className="text-gray-600">{new Date(s.generated_at).toLocaleTimeString()}</span>
            </div>
          </div>
        ))}
      </div>
    </div>
  );
}
