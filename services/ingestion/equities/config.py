from __future__ import annotations

from common.config import BaseIngestionSettings


class EquitiesSettings(BaseIngestionSettings):
    alpaca_api_key: str
    alpaca_api_secret: str
    # Only used by backfill.py (a batch job) — the live-polling main.py
    # daemon has no DB dependency and never reads this.
    database_url: str = "postgresql+asyncpg://apex:apex_dev@db:5432/apex"
    # Trading API (account/clock) vs Data API (quotes) are different hosts —
    # live_trader.py only ever talked to the trading host; there was no
    # existing pattern for the data host to port, see alpaca_client.py.
    alpaca_trading_base_url: str = "https://paper-api.alpaca.markets"
    alpaca_data_base_url: str = "https://data.alpaca.markets"
    # Alpaca's documented default per-key limit is 200 req/min across both
    # hosts; kept conservative headroom below that.
    alpaca_rate_limit_per_minute: int = 180

    # Default universe: the tickers actually appearing in
    # StatisticalArbitrageEngine/live_ranked_pairs.csv (real output, not a
    # placeholder list) — so equities-ingest is immediately useful to the
    # StatArb strategy once Phase 2 wires it up.
    equities_symbols: str = (
        "AVB,AXP,BAC,C,CPB,CVX,DUK,DVN,EQR,ESS,FITB,GIS,GS,MAA,MS,PNC,PSX,TFC,UDR,VLO,WEC,WFC"
    )
    equities_poll_interval_s: float = 5.0
    # consecutive poll failures before FeedHealthEvent(status=down); a single
    # transient failure only degrades, per ARCHITECTURE.md §5's spirit of
    # not flapping alerts on noise (same reasoning as the strategy demotion
    # rule's "N consecutive windows", scaled down for a much tighter loop).
    degraded_after_failures: int = 1
    down_after_failures: int = 3

    @property
    def symbols(self) -> list[str]:
        return [s.strip().upper() for s in self.equities_symbols.split(",") if s.strip()]
