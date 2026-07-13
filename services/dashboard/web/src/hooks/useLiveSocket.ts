import { useEffect, useRef, useState } from "react";
import { getAccessToken } from "../api/client";
import type { LiveMessage } from "../api/types";

const WS_URL = (import.meta.env.VITE_WS_URL as string | undefined) ?? "ws://localhost:8000/ws/live";
const RECONNECT_DELAY_MS = 3000;

/** Connects to dashboard/app/api/routes/ws.py's live-push endpoint,
 * reconnecting on close (token expiry, server restart, network blip)
 * since this is meant to run unattended on a desk, not be manually
 * refreshed. Returns the most recent message per type, keyed so the
 * caller can pull whichever one it cares about. */
export function useLiveSocket() {
  const [lastMarketEvent, setLastMarketEvent] = useState<LiveMessage | null>(null);
  const [lastFeedHealth, setLastFeedHealth] = useState<LiveMessage | null>(null);
  const [regimeLabel, setRegimeLabel] = useState<string | null>(null);
  const [connected, setConnected] = useState(false);
  const socketRef = useRef<WebSocket | null>(null);

  useEffect(() => {
    let cancelled = false;
    let reconnectTimer: ReturnType<typeof setTimeout>;

    function connect() {
      const token = getAccessToken();
      if (!token || cancelled) return;

      const socket = new WebSocket(`${WS_URL}?token=${encodeURIComponent(token)}`);
      socketRef.current = socket;

      socket.onopen = () => setConnected(true);

      socket.onmessage = (event) => {
        try {
          const message = JSON.parse(event.data) as LiveMessage;
          if (message.type === "market_event") setLastMarketEvent(message);
          else if (message.type === "feed_health") setLastFeedHealth(message);
          else if (message.type === "regime") setRegimeLabel(message.data.label);
        } catch {
          // malformed frame — ignore rather than crash the socket handler
        }
      };

      socket.onclose = () => {
        setConnected(false);
        if (!cancelled) {
          reconnectTimer = setTimeout(connect, RECONNECT_DELAY_MS);
        }
      };

      socket.onerror = () => socket.close();
    }

    connect();

    return () => {
      cancelled = true;
      clearTimeout(reconnectTimer);
      socketRef.current?.close();
    };
  }, []);

  return { connected, lastMarketEvent, lastFeedHealth, regimeLabel };
}
