import TopBar, { useTopBarSocket } from "../components/TopBar";
import PositionsTable from "../components/PositionsTable";
import StrategyPanel from "../components/StrategyPanel";
import RiskPanel from "../components/RiskPanel";
import SignalFeed from "../components/SignalFeed";

export default function Dashboard() {
  const socket = useTopBarSocket();

  return (
    <div className="flex min-h-screen flex-col bg-panel">
      <TopBar socket={socket} />

      <main className="grid flex-1 grid-cols-3 gap-3 p-3">
        <div className="col-span-2 flex flex-col gap-3">
          <PositionsTable />
          <SignalFeed />
        </div>
        <div className="flex flex-col gap-3">
          <StrategyPanel />
          <RiskPanel />
        </div>
      </main>
    </div>
  );
}
