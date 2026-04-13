import { useState, useEffect, useRef } from "react";

interface WorkflowStep {
  tool: string;
  params: Record<string, unknown>;
}

interface WorkflowResult {
  steps: WorkflowStep[];
  results: string[];
  error: string | null;
}

interface StreamResponse {
  session_id: string;
  vnc_path: string;
  message?: string;
}

export default function WorkflowRunner() {
  const [url, setUrl] = useState("");
  const [action, setAction] = useState("");
  const [result, setResult] = useState<WorkflowResult | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [streamId, setStreamId] = useState<string | null>(null);
  const [vncUrl, setVncUrl] = useState<string | null>(null);
  const [liveSteps, setLiveSteps] = useState<WorkflowStep[]>([]);
  const [liveResults, setLiveResults] = useState<string[]>([]);
  const [showStream, setShowStream] = useState(false);
  const eventSourceRef = useRef<EventSource | null>(null);

  const stopStream = () => {
    if (eventSourceRef.current) {
      eventSourceRef.current.close();
      eventSourceRef.current = null;
    }
    setShowStream(false);
    setVncUrl(null);
    setStreamId(null);
  };

  const runWorkflowStream = async () => {
    if (!url || !action) return;
    setLoading(true);
    setError(null);
    setResult(null);
    setLiveSteps([]);
    setLiveResults([]);
    setShowStream(true);

    try {
      // Start streaming workflow
      const res = await fetch(`${import.meta.env.VITE_API_URL}/workflow/stream`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url, action_to_perform: action }),
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data: StreamResponse = await res.json();
      const sessionId = data.session_id;

      // Construct VNC URL — noVNC requires host and port params for WebSocket connection
      // vnc_path is like /workflow/vnc/vnc.html, frontend appends ?host=&port=
      const vncHost = window.location.hostname;
      const vncFullUrl = `${data.vnc_path}?host=${vncHost}&port=6080&autoconnect=1`;
      setVncUrl(vncFullUrl);
      setStreamId(sessionId);

      // Connect to SSE stream for live updates
      const eventSource = new EventSource(
        `${import.meta.env.VITE_API_URL}/workflow/events/${sessionId}`
      );
      eventSourceRef.current = eventSource;

      eventSource.addEventListener("update", (e) => {
        try {
          const data = JSON.parse(e.data);
          setLiveSteps(data.steps || []);
          setLiveResults(data.results || []);
          if (data.error) setError(data.error);
        } catch {}
      });

      eventSource.addEventListener("done", (e) => {
        eventSource.close();
        eventSourceRef.current = null;
        // Use result from SSE event directly — no need for separate /result call
        try {
          const data = JSON.parse(e.data);
          setResult({ steps: data.steps || [], results: data.results || [], error: data.error || null });
          if (data.error) setError(data.error);
        } catch {
          setError("Failed to parse workflow result");
        } finally {
          setLoading(false);
          setShowStream(false);
        }
      });

      eventSource.addEventListener("error", () => {
        eventSource.close();
        setError("Stream connection lost");
        setLoading(false);
        setShowStream(false);
      });
    } catch (e) {
      setError(e instanceof Error ? e.message : "Unknown error");
      setLoading(false);
      setShowStream(false);
    }
  };

  // Cleanup on unmount
  useEffect(() => {
    return () => {
      if (eventSourceRef.current) {
        eventSourceRef.current.close();
      }
    };
  }, []);

  return (
    <div className="w-full space-y-6">
      {/* Input form */}
      <div className="bg-slate-800 rounded-xl p-6 space-y-4 shadow-xl">
        <div>
          <label className="block text-sm font-medium text-slate-300 mb-1">URL</label>
          <input
            type="text"
            value={url}
            onChange={(e) => setUrl(e.target.value)}
            placeholder="https://example.com"
            className="w-full bg-slate-900 border border-slate-600 rounded-lg px-4 py-2 text-white placeholder-slate-500 focus:outline-none focus:ring-2 focus:ring-blue-500"
          />
        </div>
        <div>
          <label className="block text-sm font-medium text-slate-300 mb-1">Action</label>
          <textarea
            value={action}
            onChange={(e) => setAction(e.target.value)}
            placeholder="search for llama and press Enter"
            rows={3}
            className="w-full bg-slate-900 border border-slate-600 rounded-lg px-4 py-2 text-white placeholder-slate-500 focus:outline-none focus:ring-2 focus:ring-blue-500 resize-none"
          />
        </div>
        <div className="flex gap-3">
          <button
            onClick={runWorkflowStream}
            disabled={loading || !url || !action}
            className="flex-1 bg-purple-600 hover:bg-purple-500 disabled:bg-slate-600 disabled:cursor-not-allowed text-white font-medium py-2 px-4 rounded-lg transition-colors"
          >
            {loading ? "Running..." : "Run (Live)"}
          </button>
          {showStream && (
            <button
              onClick={stopStream}
              className="bg-red-600 hover:bg-red-500 text-white font-medium py-2 px-4 rounded-lg transition-colors"
            >
              Stop
            </button>
          )}
        </div>
      </div>

      {error && (
        <div className="bg-red-900/50 border border-red-700 rounded-xl p-4 text-red-300">
          {error}
        </div>
      )}

      {/* Live browser stream */}
      {showStream && vncUrl && (
        <div className="bg-slate-800 rounded-xl p-4 space-y-3 shadow-xl">
          <div className="flex items-center justify-between">
            <h3 className="text-sm font-medium text-slate-300">Live Browser</h3>
            <span className="text-xs text-green-400 animate-pulse">● Streaming</span>
          </div>
          <iframe
            key={streamId ?? "stream"}
            src={vncUrl}
            className="w-full border border-slate-600 rounded-lg"
            style={{ height: "540px" }}
            allow="fullscreen"
            title="Browser Stream"
          />
        </div>
      )}

      {/* Live results panel */}
      {(showStream || result) && (
        <div className="bg-slate-800 rounded-xl p-6 space-y-4 shadow-xl">
          <h2 className="text-lg font-semibold text-white">
            {showStream ? "Live Results" : "Results"}
          </h2>

          {(liveSteps.length > 0 || result?.steps) && (
            <div>
              <h3 className="text-sm font-medium text-slate-400 mb-2">
                Steps ({(result?.steps || liveSteps).length})
              </h3>
              <ul className="space-y-1">
                {(result?.steps || liveSteps).map((step, i) => (
                  <li
                    key={i}
                    className="bg-slate-900 rounded-lg px-3 py-2 text-sm font-mono text-slate-300"
                  >
                    <span className="text-blue-400">{step.tool}</span>
                    {step.params && Object.keys(step.params).length > 0 && (
                      <span className="text-slate-500 ml-2">
                        {JSON.stringify(step.params)}
                      </span>
                    )}
                  </li>
                ))}
              </ul>
            </div>
          )}

          {(liveResults.length > 0 || result?.results) && (
            <div>
              <h3 className="text-sm font-medium text-slate-400 mb-2">Execution Results</h3>
              <ul className="space-y-1">
                {(result?.results || liveResults).map((r, i) => (
                  <li
                    key={i}
                    className="bg-slate-900 rounded-lg px-3 py-2 text-sm text-green-400 break-all"
                  >
                    {r}
                  </li>
                ))}
              </ul>
            </div>
          )}

          {result?.error && (
            <div className="bg-red-900/50 border border-red-700 rounded-lg px-3 py-2 text-sm text-red-300">
              Error: {result.error}
            </div>
          )}
        </div>
      )}
    </div>
  );
}
