// Mirrors dashboard/app/api/routes/*.py's JSON response shapes.

export interface Instrument {
  symbol: string;
  asset_class: string;
  venue: string;
}

export interface PositionLeg {
  instrument: Instrument;
  quantity: string | number;
  entry_price: string | number;
  current_price: string | number | null;
}

// Distinct from PositionLeg — common.signal_contracts.SignalLeg carries
// direction/weight, not quantity/entry_price. Both were incorrectly
// conflated into one PositionLeg type before, which is how `leg.symbol`
// (correct for neither shape — both nest it under `instrument`) went
// unnoticed until a real position/signal with real legs was actually
// rendered.
export interface SignalLeg {
  instrument: Instrument;
  direction: "long" | "short" | "flat";
  weight: number | null;
}

export interface Position {
  position_id: string;
  strategy_id: string;
  legs: PositionLeg[];
  status: "open" | "closed" | "reduce_only";
  opened_at: string;
  closed_at: string | null;
  realized_pnl: number;
  unrealized_pnl: number;
  sizing_method: string;
  risk_checks_passed: string[];
}

export interface PositionsSummary {
  open_count: number;
  closed_count: number;
  total_unrealized_pnl: number;
  total_realized_pnl: number;
  by_strategy: Record<string, number>;
}

export interface LatestMetric {
  metric_type: "sharpe" | "brier" | "accuracy";
  value: number;
  threshold: number;
  passed: boolean;
  window_start: string;
  window_end: string;
}

export interface StrategyStatus {
  strategy_id: string;
  status: "candidate" | "validating" | "live" | "shadow" | "benched";
  consecutive_failures: number;
  consecutive_passes: number;
  demotion_threshold: number;
  promotion_threshold: number;
  latest_metric: LatestMetric | null;
}

export interface RiskLimit {
  limit_id: string;
  scope: "strategy" | "instrument" | "correlated_group" | "portfolio";
  scope_key: string;
  limit_type: "max_exposure" | "max_drawdown" | "max_correlated_exposure" | "kelly_cap";
  threshold: number;
  current_utilization: number;
  utilization_pct: number;
  breach_action: "block" | "reduce_only" | "alert_only";
  updated_at: string;
}

export interface SignalFeedItem {
  signal_id: string;
  strategy_id: string;
  strategy_version: string;
  generated_at: string;
  legs: SignalLeg[];
  confidence: number;
  statistical_basis: {
    type: string;
    value: number;
    supporting_metrics: Record<string, number>;
  };
  horizon_seconds: number;
  regime_context: string | null;
  received_at: string;
}

// WebSocket live-push message shapes — dashboard/app/ws.py
export type LiveMessage =
  | { type: "market_event"; data: Record<string, unknown> }
  | { type: "feed_health"; data: Record<string, unknown> }
  | { type: "regime"; data: { label: string | null } };
