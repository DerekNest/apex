import { useQuery } from "@tanstack/react-query";
import { api } from "./client";
import type { Position, PositionsSummary, RiskLimit, SignalFeedItem, StrategyStatus } from "./types";

// staleTime 30s / retry 1 matches Wissehr's App.tsx QueryClientProvider
// defaults — these are dashboard reads backed by live WebSocket pushes
// for anything truly real-time, not the query cache's job.

export function usePositions(status?: string) {
  return useQuery({
    queryKey: ["positions", status ?? "all"],
    queryFn: async () => {
      const { data } = await api.get<Position[]>("/positions", { params: status ? { status } : {} });
      return data;
    },
    refetchInterval: 10_000,
  });
}

export function usePositionsSummary() {
  return useQuery({
    queryKey: ["positions", "summary"],
    queryFn: async () => {
      const { data } = await api.get<PositionsSummary>("/positions/summary");
      return data;
    },
    refetchInterval: 10_000,
  });
}

export function useStrategies() {
  return useQuery({
    queryKey: ["strategies"],
    queryFn: async () => {
      const { data } = await api.get<StrategyStatus[]>("/strategies");
      return data;
    },
    refetchInterval: 15_000,
  });
}

export function useRiskLimits() {
  return useQuery({
    queryKey: ["risk-limits"],
    queryFn: async () => {
      const { data } = await api.get<RiskLimit[]>("/risk-limits");
      return data;
    },
    refetchInterval: 10_000,
  });
}

export function useSignalFeed(strategyId?: string) {
  return useQuery({
    queryKey: ["signals", strategyId ?? "all"],
    queryFn: async () => {
      const { data } = await api.get<SignalFeedItem[]>("/signals", { params: strategyId ? { strategy_id: strategyId } : {} });
      return data;
    },
    refetchInterval: 10_000,
  });
}
