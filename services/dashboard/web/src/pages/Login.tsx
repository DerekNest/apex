import { FormEvent, useState } from "react";
import { useNavigate } from "react-router-dom";
import axios from "axios";
import { api, saveTokens } from "../api/client";

export default function Login() {
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const navigate = useNavigate();

  async function handleSubmit(e: FormEvent) {
    e.preventDefault();
    setError(null);
    setLoading(true);
    try {
      const form = new URLSearchParams();
      form.set("username", username);
      form.set("password", password);
      const { data } = await api.post("/auth/login", form, {
        headers: { "Content-Type": "application/x-www-form-urlencoded" },
      });
      saveTokens(data.access_token, data.refresh_token);
      navigate("/");
    } catch (err) {
      if (axios.isAxiosError(err) && err.response?.status === 401) {
        setError("Incorrect username or password.");
      } else {
        setError("Login failed — is the API reachable?");
      }
    } finally {
      setLoading(false);
    }
  }

  return (
    <div className="min-h-screen flex items-center justify-center bg-panel">
      <form onSubmit={handleSubmit} className="w-80 space-y-4 rounded-lg border border-border bg-panel-alt p-6">
        <div>
          <h1 className="text-lg font-semibold text-gray-100">APEX</h1>
          <p className="text-xs text-gray-400">Sign in to the trading desk</p>
        </div>

        {error && <p className="rounded bg-negative/10 px-3 py-2 text-sm text-negative">{error}</p>}

        <div className="space-y-1">
          <label className="text-xs text-gray-400">Username</label>
          <input
            className="w-full rounded border border-border bg-panel px-3 py-2 text-sm text-gray-100 focus:border-gray-500 focus:outline-none"
            value={username}
            onChange={(e) => setUsername(e.target.value)}
            autoFocus
          />
        </div>

        <div className="space-y-1">
          <label className="text-xs text-gray-400">Password</label>
          <input
            type="password"
            className="w-full rounded border border-border bg-panel px-3 py-2 text-sm text-gray-100 focus:border-gray-500 focus:outline-none"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
          />
        </div>

        <button
          type="submit"
          disabled={loading}
          className="w-full rounded bg-gray-100 px-3 py-2 text-sm font-medium text-panel hover:bg-white disabled:opacity-50"
        >
          {loading ? "Signing in…" : "Sign in"}
        </button>
      </form>
    </div>
  );
}
