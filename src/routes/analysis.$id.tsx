import { createFileRoute, useNavigate, Link } from "@tanstack/react-router";
import { useEffect, useState, useRef, useCallback } from "react";
import { supabase } from "@/integrations/supabase/client";
import { useAuth } from "@/hooks/useAuth";
import { SiteHeader } from "@/components/SiteHeader";
import { EvidenceBadge } from "@/components/EvidenceBadge";
import { CustodyTimeline } from "@/components/CustodyTimeline";
import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import {
  Loader2, ArrowLeft, AlertCircle, Clock, Users, FileText,
  Sparkles, Calendar, Download, MessageSquare, Send, User,
  ChevronDown, ChevronUp, Copy, Check, Mic, MicOff, RefreshCw, Pencil,
  Shield
} from "lucide-react";
import { toast } from "sonner";
import { WORKER_URL, workerPostJson } from "@/lib/worker";

export const Route = createFileRoute("/analysis/$id")({
  component: AnalysisPage,
});

type Analysis = {
  id: string;
  youtube_url: string;
  youtube_id: string | null;
  title: string | null;
  channel: string | null;
  thumbnail_url: string | null;
  status: string;
  summary: string | null;
  polished_transcript: string | null;
  expanded_notes: string | null;
  likely_production_date: string | null;
  production_date_reasoning: string | null;
  published_at: string | null;
  sentiment: any;
  error_message: string | null;
  raw_transcript: any;
  evidence_hash: string | null;
  captured_at: string | null;
  capture_metadata: any;
};

type Utterance = {
  id: string;
  diarization_label: string | null;
  start_seconds: number | null;
  end_seconds: number | null;
  text: string;
};

type ChatMessage = {
  role: "user" | "assistant";
  content: string;
  updates?: Record<string, string>;
};

const STATUS_STEPS = ["pending", "extracting", "transcribing", "processing", "complete"];

const STATUS_RANGES: Record<string, [number, number]> = {
  pending:      [0, 8],
  extracting:   [8, 32],
  transcribing: [32, 68],
  processing:   [68, 99],
  complete:     [100, 100],
  failed:       [0, 0],
};

function formatSeconds(s: number | null): string {
  if (s == null) return "";
  const m = Math.floor(s / 60);
  const sec = Math.floor(s % 60);
  return `${m}:${sec.toString().padStart(2, "0")}`;
}

/**
 * Strip any residual markdown from text for clean legal display.
 * v15+: AI outputs are already plain text, but this catches legacy content.
 */
function stripMarkdown(text: string): string {
  return text
    .replace(/^#{1,6}\s+/gm, "")
    .replace(/\*\*(.+?)\*\*/g, "$1")
    .replace(/\*(.+?)\*/g, "$1")
    .replace(/`(.+?)`/g, "$1")
    .replace(/^>\s+/gm, "")
    .replace(/^[-*+]\s+/gm, "  - ")
    .replace(/!\[([^\]]*)\]\([^)]+\)/g, "$1")
    .replace(/\[([^\]]+)\]\([^)]+\)/g, "$1");
}

function EditableContent({
  value,
  analysisId,
  field,
  onUpdate,
  placeholder = "Nothing here yet.",
}: {
  value: string | null;
  analysisId: string;
  field: string;
  onUpdate: () => void;
  placeholder?: string;
}) {
  const [editing, setEditing] = useState(false);
  const [editValue, setEditValue] = useState(value ?? "");
  const [saving, setSaving] = useState(false);

  async function save() {
    setSaving(true);
    const { error } = await supabase.from("analyses").update({ [field]: editValue } as any).eq("id", analysisId);
    setSaving(false);
    if (error) {
      toast.error(error.message);
    } else {
      setEditing(false);
      onUpdate();
      toast.success("Saved");
    }
  }

  if (editing) {
    return (
      <div>
        <textarea
          value={editValue}
          onChange={(e) => setEditValue(e.target.value)}
          className="w-full text-sm leading-relaxed bg-muted rounded-lg p-3 focus:outline-none focus:ring-2 focus:ring-primary/40 resize-y min-h-[200px]"
          rows={14}
          autoFocus
        />
        <div className="flex gap-2 mt-2">
          <Button size="sm" onClick={save} disabled={saving} className="gap-1.5">
            {saving ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Check className="h-3.5 w-3.5" />}
            Save
          </Button>
          <Button size="sm" variant="ghost" onClick={() => { setEditing(false); setEditValue(value ?? ""); }}>
            Cancel
          </Button>
        </div>
      </div>
    );
  }

  return (
    <div className="relative group">
      <div className="text-sm leading-relaxed whitespace-pre-wrap">
        {value ? stripMarkdown(value) : <span className="text-muted-foreground">{placeholder}</span>}
      </div>
      <button
        onClick={() => { setEditValue(value ?? ""); setEditing(true); }}
        className="absolute top-0 right-0 p-1.5 rounded-lg hover:bg-muted text-muted-foreground opacity-0 group-hover:opacity-100 transition-opacity"
        title="Edit"
      >
        <Pencil className="h-3.5 w-3.5" />
      </button>
    </div>
  );
}

function StatusBadge({ status }: { status: string }) {
  const variants: Record<string, string> = {
    pending: "secondary",
    extracting: "secondary",
    transcribing: "secondary",
    processing: "secondary",
    complete: "default",
    failed: "destructive",
  };
  return <Badge variant={(variants[status] ?? "secondary") as any} className="capitalize">{status}</Badge>;
}

// ── Progress Bar ─────────────────────────────────────────────────────────────
function NumericalProgressBar({ status }: { status: string }) {
  const [progress, setProgress] = useState(0);
  const [elapsed, setElapsed] = useState(0);
  const [activityIdx, setActivityIdx] = useState(0);
  const intervalRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const elapsedRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const statusRef = useRef(status);

  useEffect(() => {
    statusRef.current = status;
    if (status === "complete") {
      setProgress(100);
      if (intervalRef.current) clearInterval(intervalRef.current);
      return;
    }
    if (status === "failed") {
      if (intervalRef.current) clearInterval(intervalRef.current);
      return;
    }
    const range = STATUS_RANGES[status] ?? [0, 10];
    const [min] = range;
    setProgress((prev) => Math.max(prev, min));
    if (intervalRef.current) clearInterval(intervalRef.current);
    const tickMs = 500;
    intervalRef.current = setInterval(() => {
      setProgress((prev) => {
        const currentRange = STATUS_RANGES[statusRef.current] ?? [0, 10];
        const ceiling = currentRange[1];
        const remaining = ceiling - prev;
        // Asymptotic: always moves, but slows as it approaches ceiling.
        const speed = remaining > 5 ? 0.08 : remaining > 2 ? 0.03 : 0.008;
        const jitter = 0.7 + Math.random() * 0.6;
        const next = prev + remaining * speed * jitter;
        return Math.min(next, ceiling - 0.1);
      });
    }, tickMs);
    return () => { if (intervalRef.current) clearInterval(intervalRef.current); };
  }, [status]);

  useEffect(() => {
    if (status === "complete" || status === "failed") {
      if (elapsedRef.current) clearInterval(elapsedRef.current);
      return;
    }
    elapsedRef.current = setInterval(() => setElapsed((e) => e + 1), 1000);
    return () => { if (elapsedRef.current) clearInterval(elapsedRef.current); };
  }, [status]);

  useEffect(() => {
    if (status !== "processing") return;
    const id = setInterval(() => setActivityIdx((i) => i + 1), 4000);
    return () => clearInterval(id);
  }, [status]);

  if (status === "complete" || status === "failed") return null;

  const displayPct = Math.round(progress);

  const estimateRemaining = (): string | null => {
    if (elapsed < 4 || displayPct < 5) return null;
    const pctPerSec = displayPct / elapsed;
    if (pctPerSec <= 0) return null;
    const remaining = Math.max(0, Math.ceil((100 - displayPct) / pctPerSec));
    if (remaining > 600) return null;
    if (remaining <= 5) return "a few seconds left";
    if (remaining < 60) return `~${Math.ceil(remaining / 5) * 5}s left`;
    const m = Math.floor(remaining / 60);
    const s = Math.ceil((remaining % 60) / 15) * 15;
    return s > 0 ? `~${m}m ${s}s left` : `~${m}m left`;
  };

  const processingActivities = [
    "Generating summary...",
    "Analyzing sentiment...",
    "Extracting key insights...",
    "Identifying speakers...",
    "Estimating dates...",
    "Polishing transcript...",
    "Almost there — wrapping up...",
  ];

  const labels: Record<string, string> = {
    pending: "Queued — waiting for worker...",
    extracting: "Extracting transcript from YouTube...",
    transcribing: "Processing transcript...",
    processing: processingActivities[activityIdx % processingActivities.length],
  };

  return (
    <div className="rounded-xl border border-border bg-surface/40 p-6">
      <div className="flex items-center justify-between mb-3">
        <div className="flex items-center gap-2">
          <Loader2 className="h-4 w-4 animate-spin text-primary" />
          <span className="text-sm font-medium">{labels[status] ?? "Processing..."}</span>
        </div>
        <div className="flex items-center gap-3">
          <div className="flex flex-col items-end">
            {estimateRemaining() && (
              <span className="text-xs text-muted-foreground">{estimateRemaining()}</span>
            )}
            {elapsed > 0 && (
              <span className="text-[10px] text-muted-foreground/60 tabular-nums">{Math.floor(elapsed / 60)}:{String(elapsed % 60).padStart(2, "0")} elapsed</span>
            )}
          </div>
          <span className="text-2xl font-bold tabular-nums text-primary">{displayPct}%</span>
        </div>
      </div>
      <div className="w-full bg-muted rounded-full h-3 overflow-hidden">
        <div
          className="bg-gradient-to-r from-primary to-primary/80 h-3 rounded-full transition-all duration-500 ease-out relative"
          style={{ width: `${displayPct}%` }}
        >
          <div className="absolute inset-0 bg-white/20 animate-pulse rounded-full" />
        </div>
      </div>
      <div className="flex justify-between mt-2">
        {STATUS_STEPS.slice(0, -1).map((step, i) => {
          const isActive = status === step;
          const isDone = STATUS_STEPS.indexOf(status) > i;
          return (
            <span key={step} className={`text-xs capitalize transition-colors ${
              isActive ? "text-primary font-medium" : isDone ? "text-muted-foreground" : "text-muted-foreground/40"
            }`}>
              {isDone ? "✓ " : ""}{step}
            </span>
          );
        })}
      </div>
    </div>
  );
}

// ── Speaker Info Card ────────────────────────────────────────────────────────
function SpeakerInfoCard({ speakersInfo }: { speakersInfo: any[] }) {
  const [expanded, setExpanded] = useState(false);
  if (!speakersInfo?.length) return null;

  return (
    <div className="rounded-xl border border-border bg-surface/40 p-4 mb-6">
      <button
        onClick={() => setExpanded(!expanded)}
        className="flex items-center justify-between w-full"
      >
        <div className="flex items-center gap-2">
          <Users className="h-4 w-4 text-muted-foreground" />
          <span className="text-sm font-medium">
            {speakersInfo.length} speaker{speakersInfo.length > 1 ? "s" : ""} identified
          </span>
        </div>
        {expanded ? <ChevronUp className="h-4 w-4" /> : <ChevronDown className="h-4 w-4" />}
      </button>
      {expanded && (
        <div className="mt-3 space-y-2">
          {speakersInfo.map((sp: any, i: number) => (
            <div key={i} className="flex items-start gap-3 p-2 rounded-lg bg-muted/50">
              <div className="h-8 w-8 rounded-full bg-primary/10 grid place-items-center shrink-0">
                <User className="h-4 w-4 text-primary" />
              </div>
              <div className="min-w-0">
                <div className="flex items-center gap-2">
                  <span className="text-sm font-medium">{sp.likely_name || sp.label}</span>
                  {sp.speaking_percentage != null && (
                    <span className="text-xs text-muted-foreground">{sp.speaking_percentage}%</span>
                  )}
                </div>
                {sp.role && <p className="text-xs text-muted-foreground">{sp.role}</p>}
              </div>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

// ── AI Model Info Badge ───────────────────────────────────────────────────────
function ModelInfoBadge({ analysis }: { analysis: Analysis }) {
  const modelInfo = analysis.raw_transcript?.ai_model_info;
  if (!modelInfo) return null;

  return (
    <div className="flex items-center gap-2 flex-wrap text-xs text-muted-foreground">
      <Badge variant="outline" className="gap-1 text-[10px]">
        <Sparkles className="h-3 w-3" />
        {modelInfo.primary_model || "AI"}
      </Badge>
      {modelInfo.processing_time_seconds && (
        <Badge variant="outline" className="gap-1 text-[10px]">
          <Clock className="h-3 w-3" />
          {modelInfo.processing_time_seconds}s
        </Badge>
      )}
      {modelInfo.note_length && (
        <Badge variant="outline" className="gap-1 text-[10px]">
          <FileText className="h-3 w-3" />
          {modelInfo.note_length} notes
        </Badge>
      )}
      {modelInfo.models_used && modelInfo.models_used.length > 1 && (
        <span className="text-[10px] opacity-60">
          Also used: {modelInfo.models_used.filter((m: string) => m !== modelInfo.primary_model).join(", ")}
        </span>
      )}
    </div>
  );
}

// ── Notes Tab with Reprocess & Length Control ─────────────────────────────────
function NotesTab({ analysis, onUpdate }: { analysis: Analysis; onUpdate: () => void }) {
  const [noteLength, setNoteLength] = useState<"short" | "medium" | "detailed">("medium");
  const [reprocessing, setReprocessing] = useState(false);

  async function handleReprocess() {
    setReprocessing(true);
    try {
      const res = await fetch(`${WORKER_URL}/reprocess-insights`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          analysis_id: analysis.id,
          note_length: noteLength,
        }),
      });
      const data = await res.json();
      if (data.error) {
        toast.error(data.error);
        setReprocessing(false);
      } else {
        toast.success("Reprocessing started — this may take a minute");
        // Poll for completion
        const poll = setInterval(async () => {
          onUpdate();
        }, 3000);
        setTimeout(() => {
          clearInterval(poll);
          setReprocessing(false);
          onUpdate();
        }, 90000);
        // Also listen for status change via existing realtime subscription
        setTimeout(() => {
          setReprocessing(false);
          onUpdate();
        }, 5000);
      }
    } catch (err: any) {
      toast.error(err.message);
      setReprocessing(false);
    }
  }

  return (
    <div className="rounded-xl border border-border bg-surface/40 p-6">
      <div className="flex items-center justify-between mb-4">
        <h2 className="font-display text-lg font-semibold">Expanded Notes</h2>
        <div className="flex items-center gap-2">
          <select
            value={noteLength}
            onChange={(e) => setNoteLength(e.target.value as any)}
            className="text-xs bg-muted border border-border rounded-lg px-2 py-1.5 focus:outline-none focus:ring-2 focus:ring-primary/40"
            disabled={reprocessing}
          >
            <option value="short">Short</option>
            <option value="medium">Medium</option>
            <option value="detailed">Detailed</option>
          </select>
          <Button
            size="sm"
            variant="outline"
            onClick={handleReprocess}
            disabled={reprocessing}
            className="gap-1.5"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${reprocessing ? "animate-spin" : ""}`} />
            {reprocessing ? "Reprocessing…" : "Reprocess"}
          </Button>
        </div>
      </div>
      <EditableContent
        value={analysis.expanded_notes}
        analysisId={analysis.id}
        field="expanded_notes"
        onUpdate={onUpdate}
        placeholder="No notes available."
      />
    </div>
  );
}

// ── AI Chat Panel ────────────────────────────────────────────────────────────
function AIChatPanel({ analysisId, onUpdate }: { analysisId: string; onUpdate: () => void }) {
  const { user } = useAuth();
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [input, setInput] = useState("");
  const [sending, setSending] = useState(false);
  const [isListening, setIsListening] = useState(false);
  const recognitionRef = useRef<any>(null);
  const scrollRef = useRef<HTMLDivElement>(null);

  // Web Speech API voice input
  const toggleVoice = useCallback(() => {
    const SpeechRecognition = (window as any).SpeechRecognition || (window as any).webkitSpeechRecognition;
    if (!SpeechRecognition) {
      toast.error("Speech recognition not supported in this browser");
      return;
    }

    if (isListening && recognitionRef.current) {
      recognitionRef.current.stop();
      setIsListening(false);
      return;
    }

    const recognition = new SpeechRecognition();
    recognition.continuous = false;
    recognition.interimResults = false;
    recognition.lang = "en-US";

    recognition.onresult = (event: any) => {
      const transcript = event.results[0][0].transcript;
      setInput((prev) => (prev ? prev + " " + transcript : transcript));
      setIsListening(false);
    };

    recognition.onerror = () => setIsListening(false);
    recognition.onend = () => setIsListening(false);

    recognitionRef.current = recognition;
    recognition.start();
    setIsListening(true);
  }, [isListening]);

  useEffect(() => {
    if (scrollRef.current) {
      scrollRef.current.scrollTop = scrollRef.current.scrollHeight;
    }
  }, [messages]);

  async function sendMessage(e: React.FormEvent) {
    e.preventDefault();
    if (!input.trim() || sending) return;

    const userMsg = input.trim();
    setInput("");
    setMessages((prev) => [...prev, { role: "user", content: userMsg }]);
    setSending(true);

    try {
      const res = await fetch(`${WORKER_URL}/chat`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          analysis_id: analysisId,
          message: userMsg,
          user_id: user?.id,
        }),
      });
      const data = await res.json();
      if (data.error) {
        setMessages((prev) => [...prev, { role: "assistant", content: `Error: ${data.error}` }]);
      } else {
        setMessages((prev) => [...prev, {
          role: "assistant",
          content: data.response,
          updates: data.updates_applied,
        }]);
        if (data.updates_applied && Object.keys(data.updates_applied).length > 0) {
          // Small delay to let DB write settle before re-fetching
          setTimeout(() => onUpdate(), 800);
          toast.success("Analysis updated!");
        }
      }
    } catch (err: any) {
      setMessages((prev) => [...prev, { role: "assistant", content: `Error: ${err.message}` }]);
    } finally {
      setSending(false);
    }
  }

  return (
    <div className="rounded-xl border border-border bg-surface/40 flex flex-col" style={{ height: "500px" }}>
      <div className="px-4 py-3 border-b border-border flex items-center gap-2">
        <MessageSquare className="h-4 w-4 text-primary" />
        <span className="text-sm font-medium">AI Chat</span>
        <span className="text-xs text-muted-foreground ml-auto">Ask questions or request changes</span>
      </div>

      <div ref={scrollRef} className="flex-1 overflow-y-auto p-4 space-y-3">
        {messages.length === 0 && (
          <div className="text-center py-8">
            <MessageSquare className="h-8 w-8 text-muted-foreground/30 mx-auto mb-3" />
            <p className="text-sm text-muted-foreground">
              Ask anything about this video. You can also tell me to fix dates, names, or details.
            </p>
            <div className="flex flex-wrap justify-center gap-2 mt-4">
              {["Fix the recording date", "Who are the speakers?", "Summarize the key claims", "Update the notes"].map((s) => (
                <button
                  key={s}
                  onClick={() => setInput(s)}
                  className="text-xs px-3 py-1.5 rounded-full border border-border hover:bg-muted transition-colors"
                >
                  {s}
                </button>
              ))}
            </div>
          </div>
        )}
        {messages.map((msg, i) => (
          <div key={i} className={`flex ${msg.role === "user" ? "justify-end" : "justify-start"}`}>
            <div className={`max-w-[85%] rounded-xl px-4 py-2.5 text-sm ${
              msg.role === "user"
                ? "bg-primary text-primary-foreground"
                : "bg-muted"
            }`}>
              <p className="whitespace-pre-wrap">{msg.content}</p>
              {msg.updates && Object.keys(msg.updates).length > 0 && (
                <div className="mt-2 pt-2 border-t border-white/20 text-xs opacity-80">
                  ✓ Updated: {Object.keys(msg.updates).join(", ")}
                </div>
              )}
            </div>
          </div>
        ))}
        {sending && (
          <div className="flex justify-start">
            <div className="bg-muted rounded-xl px-4 py-2.5">
              <Loader2 className="h-4 w-4 animate-spin" />
            </div>
          </div>
        )}
      </div>

      <form onSubmit={sendMessage} className="p-3 border-t border-border flex gap-2">
        <input
          value={input}
          onChange={(e) => setInput(e.target.value)}
          placeholder="Ask about this video or request changes..."
          className="flex-1 bg-muted rounded-lg px-4 py-2 text-sm placeholder:text-muted-foreground focus:outline-none focus:ring-2 focus:ring-primary/40"
          disabled={sending}
        />
        <Button
          type="button"
          size="sm"
          variant={isListening ? "destructive" : "outline"}
          onClick={toggleVoice}
          title={isListening ? "Stop listening" : "Voice input"}
        >
          {isListening ? <MicOff className="h-4 w-4 animate-pulse" /> : <Mic className="h-4 w-4" />}
        </Button>
        <Button type="submit" size="sm" disabled={!input.trim() || sending}>
          <Send className="h-4 w-4" />
        </Button>
      </form>
    </div>
  );
}

// ── Polished Transcript View ─────────────────────────────────────────────────
function PolishedTranscriptView({
  transcript,
  analysisId,
  onUpdate,
}: {
  transcript: string | null;
  analysisId: string;
  onUpdate: () => void;
}) {
  const [copied, setCopied] = useState(false);
  const [editing, setEditing] = useState(false);
  const [editValue, setEditValue] = useState(transcript ?? "");
  const [saving, setSaving] = useState(false);

  function handleCopy() {
    navigator.clipboard.writeText(transcript ?? "");
    setCopied(true);
    setTimeout(() => setCopied(false), 2000);
    toast.success("Transcript copied!");
  }

  async function save() {
    setSaving(true);
    const { error } = await supabase.from("analyses").update({ polished_transcript: editValue }).eq("id", analysisId);
    setSaving(false);
    if (error) {
      toast.error(error.message);
    } else {
      setEditing(false);
      onUpdate();
      toast.success("Saved");
    }
  }

  if (!transcript && !editing) {
    return <p className="text-sm text-muted-foreground">No polished transcript available.</p>;
  }

  if (editing) {
    return (
      <div>
        <textarea
          value={editValue}
          onChange={(e) => setEditValue(e.target.value)}
          className="w-full text-sm leading-relaxed bg-muted rounded-lg p-3 focus:outline-none focus:ring-2 focus:ring-primary/40 resize-y min-h-[400px]"
          rows={20}
          autoFocus
        />
        <div className="flex gap-2 mt-2">
          <Button size="sm" onClick={save} disabled={saving} className="gap-1.5">
            {saving ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Check className="h-3.5 w-3.5" />}
            Save
          </Button>
          <Button size="sm" variant="ghost" onClick={() => { setEditing(false); setEditValue(transcript ?? ""); }}>
            Cancel
          </Button>
        </div>
      </div>
    );
  }

  const lines = (transcript ?? "").split("\n").filter((l) => l.trim());

  return (
    <div>
      <div className="flex justify-end gap-2 mb-3">
        <Button variant="ghost" size="sm" onClick={() => { setEditValue(transcript ?? ""); setEditing(true); }}>
          <Pencil className="h-3.5 w-3.5 mr-1" />
          Edit
        </Button>
        <Button variant="ghost" size="sm" onClick={handleCopy}>
          {copied ? <Check className="h-3.5 w-3.5 mr-1" /> : <Copy className="h-3.5 w-3.5 mr-1" />}
          {copied ? "Copied" : "Copy"}
        </Button>
      </div>
      <div className="space-y-3 max-h-[600px] overflow-y-auto pr-2">
        {lines.map((line, i) => {
          const speakerMatch = line.match(/^\*\*(.+?)\*\*:\s*(.*)/);
          if (speakerMatch) {
            return (
              <div key={i} className="flex gap-3">
                <div className="shrink-0 pt-0.5">
                  <span className="inline-block bg-primary/10 text-primary text-xs font-semibold px-2.5 py-1 rounded-full whitespace-nowrap">
                    {speakerMatch[1]}
                  </span>
                </div>
                <p className="text-sm leading-relaxed">{speakerMatch[2]}</p>
              </div>
            );
          }
          const tsMatch = line.match(/^\[(\d+:\d+)\]\s*(.*)/);
          if (tsMatch) {
            return (
              <div key={i} className="flex gap-3">
                <span className="text-xs text-muted-foreground tabular-nums pt-0.5 shrink-0">{tsMatch[1]}</span>
                <p className="text-sm leading-relaxed">{tsMatch[2]}</p>
              </div>
            );
          }
          return <p key={i} className="text-sm leading-relaxed">{line}</p>;
        })}
      </div>
    </div>
  );
}

// ── Export ────────────────────────────────────────────────────────────────────
function ExportButton({ analysisId, title }: { analysisId: string; title: string }) {
  const [exporting, setExporting] = useState(false);

  async function handleExport() {
    setExporting(true);
    try {
      const data = await workerPostJson<{ error?: string; text?: string; title?: string }>(
        "/export",
        { analysis_id: analysisId },
      );
      if (data.error) {
        toast.error(data.error);
        return;
      }
      if (!data.text) {
        toast.error("Export returned no content");
        return;
      }
      // Download as text file
      const blob = new Blob([data.text], { type: "text/markdown;charset=utf-8" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      const safeName = (data.title || title || "export").replace(/[^a-z0-9]/gi, "_").slice(0, 60);
      a.download = `TubeScribe_${safeName}.md`;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      URL.revokeObjectURL(url);
      toast.success("Export downloaded!");
    } catch (err: any) {
      toast.error(err.message);
    } finally {
      setExporting(false);
    }
  }

  return (
    <Button variant="outline" size="sm" onClick={handleExport} disabled={exporting}>
      {exporting ? <Loader2 className="h-3.5 w-3.5 animate-spin mr-1" /> : <Download className="h-3.5 w-3.5 mr-1" />}
      Export All
    </Button>
  );
}

// ── Forensic Export ───────────────────────────────────────────────────────────
function ForensicExportButton({ analysisId, title }: { analysisId: string; title: string }) {
  const [exporting, setExporting] = useState(false);

  async function handleForensicExport() {
    setExporting(true);
    try {
      const data = await workerPostJson<{ error?: string; text?: string; title?: string }>(
        "/export-forensic",
        { analysis_id: analysisId },
      );
      if (data.error) {
        toast.error(data.error);
        return;
      }
      if (!data.text) {
        toast.error("Forensic export returned no content");
        return;
      }
      const blob = new Blob([data.text], { type: "text/plain;charset=utf-8" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      const safeName = (data.title || title || "forensic").replace(/[^a-z0-9]/gi, "_").slice(0, 60);
      a.download = `Forensic_Evidence_${safeName}.txt`;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      URL.revokeObjectURL(url);
      toast.success("Forensic evidence package downloaded!");
    } catch (err: any) {
      toast.error(err.message);
    } finally {
      setExporting(false);
    }
  }

  return (
    <Button variant="outline" size="sm" onClick={handleForensicExport} disabled={exporting}>
      {exporting ? <Loader2 className="h-3.5 w-3.5 animate-spin mr-1" /> : <Shield className="h-3.5 w-3.5 mr-1" />}
      Court-Ready Export
    </Button>
  );
}

// ── Main Page ────────────────────────────────────────────────────────────────
function AnalysisPage() {
  const { id } = Route.useParams();
  const { user, loading } = useAuth();
  const navigate = useNavigate();
  const [a, setA] = useState<Analysis | null>(null);
  const [utterances, setUtterances] = useState<Utterance[]>([]);
  const [activeTab, setActiveTab] = useState<string>("summary");
  const [retrying, setRetrying] = useState(false);

  useEffect(() => {
    if (!loading && !user) navigate({ to: "/auth" });
  }, [user, loading, navigate]);

  const fetchAnalysis = useCallback(async () => {
    if (!user) return;
    const { data, error } = await supabase.from("analyses").select("*").eq("id", id).single();
    if (error) toast.error(error.message);
    else setA(data as Analysis);
  }, [id, user]);

  useEffect(() => {
    fetchAnalysis();
    const channel = supabase
      .channel(`analysis:${id}`)
      .on("postgres_changes", { event: "UPDATE", schema: "public", table: "analyses", filter: `id=eq.${id}` }, (payload) => {
        setA(payload.new as Analysis);
        if (payload.new.status === "complete") fetchUtterances();
      })
      .subscribe();
    return () => { supabase.removeChannel(channel); };
  }, [id, user]);

  async function fetchUtterances() {
    const { data } = await supabase
      .from("speaker_utterances")
      .select("id, diarization_label, start_seconds, end_seconds, text")
      .eq("analysis_id", id)
      .order("start_seconds", { ascending: true });
    if (data) setUtterances(data as Utterance[]);
  }

  useEffect(() => {
    if (a?.status === "complete") fetchUtterances();
  }, [a?.status]);

  async function retryFailedAnalysis() {
    if (!a || a.status !== "failed" || retrying) return;
    setRetrying(true);
    try {
      const { error } = await supabase
        .from("analyses")
        .update({ status: "pending", error_message: null })
        .eq("id", a.id)
        .eq("status", "failed");
      if (error) throw error;
      setA({ ...a, status: "pending", error_message: null });
      toast.success("Retry queued");
    } catch (err: any) {
      toast.error(err.message ?? "Could not retry this analysis");
    } finally {
      setRetrying(false);
    }
  }

  if (!a) {
    return (
      <div className="min-h-screen">
        <SiteHeader />
        <div className="grid place-items-center py-32">
          <Loader2 className="h-6 w-6 animate-spin text-muted-foreground" />
        </div>
      </div>
    );
  }

  // Extract speakers info from raw_transcript
  const speakersInfo = a.raw_transcript?.speakers_info || [];

  const tabs = [
    { key: "summary", label: "Summary", icon: Sparkles },
    { key: "transcript", label: "Raw Transcript", icon: Users },
    { key: "polished", label: "AI Polished", icon: FileText },
    { key: "notes", label: "Notes", icon: FileText },
    { key: "sentiment", label: "Sentiment", icon: Clock },
    { key: "chat", label: "AI Chat", icon: MessageSquare },
    { key: "forensic", label: "Chain of Custody", icon: Shield },
  ];

  return (
    <div className="min-h-screen">
      <SiteHeader />
      <main className="mx-auto max-w-4xl px-6 py-8">
        <div className="flex items-center justify-between mb-6">
          <Button asChild variant="ghost" size="sm" className="-ml-2">
            <Link to="/dashboard"><ArrowLeft className="h-4 w-4 mr-1" /> Library</Link>
          </Button>
          {a.status === "complete" && (
            <ExportButton analysisId={a.id} title={a.title ?? "export"} />
          )}
        </div>

        <div className="mb-6 flex items-start justify-between gap-4">
          <div>
            <h1 className="font-display text-3xl md:text-4xl font-semibold tracking-tight leading-tight">
              {a.title ?? "Untitled"}
            </h1>
            {a.channel && <p className="mt-2 text-muted-foreground">{a.channel}</p>}
          </div>
          <div className="flex items-center gap-2 flex-shrink-0">
            <EvidenceBadge
              analysisId={a.id}
              evidenceHash={a.evidence_hash}
              capturedAt={a.captured_at}
            />
            <StatusBadge status={a.status} />
          </div>
        </div>

        {a.youtube_id && (
          <div className="aspect-video rounded-xl overflow-hidden border border-border bg-black mb-6 shadow-[var(--shadow-card)]">
            <iframe
              src={`https://www.youtube.com/embed/${a.youtube_id}`}
              title={a.title ?? "video"}
              className="h-full w-full"
              allow="accelerometer; autoplay; clipboard-write; encrypted-media; gyroscope; picture-in-picture"
              allowFullScreen
            />
          </div>
        )}

        {a.status !== "complete" && a.status !== "failed" && (
          <div className="mb-6">
            <NumericalProgressBar status={a.status} />
          </div>
        )}

        {a.status === "failed" && (
          <div className="rounded-xl border border-destructive/40 bg-destructive/10 p-6 mb-6 flex gap-3">
            <AlertCircle className="h-5 w-5 text-destructive shrink-0 mt-0.5" />
            <div className="flex-1">
              <p className="font-medium text-destructive">Processing failed</p>
              <p className="text-sm text-muted-foreground mt-1">{a.error_message ?? "An unknown error occurred."}</p>
              <Button
                type="button"
                variant="outline"
                size="sm"
                className="mt-3"
                onClick={retryFailedAnalysis}
                disabled={retrying}
              >
                {retrying ? (
                  <Loader2 className="h-3.5 w-3.5 animate-spin" />
                ) : (
                  <RefreshCw className="h-3.5 w-3.5" />
                )}
                Retry
              </Button>
            </div>
          </div>
        )}

        {(a.likely_production_date || a.published_at) && (
          <div className="rounded-xl border border-border bg-surface/40 p-4 mb-6 flex gap-3 items-start">
            <Calendar className="h-4 w-4 text-muted-foreground mt-0.5 shrink-0" />
            <div>
              {a.published_at && (
                <p className="text-sm">
                  <span className="font-medium">YouTube upload date: </span>
                  {new Date(a.published_at).toLocaleDateString()}
                </p>
              )}
              {a.likely_production_date && (
                <>
                  <span className="text-sm font-medium">Likely recorded: </span>
                  <span className="text-sm">{a.likely_production_date}</span>
                </>
              )}
              {a.production_date_reasoning && (
                <p className="text-xs text-muted-foreground mt-1">{a.production_date_reasoning}</p>
              )}
            </div>
          </div>
        )}

        {a.status === "complete" && (
          <>
            <ModelInfoBadge analysis={a} />
            <SpeakerInfoCard speakersInfo={speakersInfo} />

            <div className="flex gap-1 border-b border-border mb-6 overflow-x-auto">
              {tabs.map(({ key, label, icon: Icon }) => (
                <button
                  key={key}
                  onClick={() => setActiveTab(key)}
                  className={`flex items-center gap-1.5 px-3 py-2.5 text-sm font-medium border-b-2 transition-colors -mb-px whitespace-nowrap ${
                    activeTab === key
                      ? "border-primary text-foreground"
                      : "border-transparent text-muted-foreground hover:text-foreground"
                  }`}
                >
                  <Icon className="h-3.5 w-3.5" />
                  {label}
                </button>
              ))}
            </div>

            {activeTab === "summary" && (
              <div className="rounded-xl border border-border bg-surface/40 p-6">
                <h2 className="font-display text-lg font-semibold mb-3">Summary</h2>
                <EditableContent
                  value={a.summary}
                  analysisId={a.id}
                  field="summary"
                  onUpdate={fetchAnalysis}
                  placeholder="No summary available."
                />
              </div>
            )}

            {activeTab === "polished" && (
              <div className="rounded-xl border border-border bg-surface/40 p-6">
                <h2 className="font-display text-lg font-semibold mb-4">AI Polished Transcript <span className="text-xs font-normal text-muted-foreground ml-2">(cleaned up by AI — use Raw for accuracy)</span></h2>
                <PolishedTranscriptView transcript={a.polished_transcript} analysisId={a.id} onUpdate={fetchAnalysis} />
              </div>
            )}

            {activeTab === "transcript" && (
              <div className="rounded-xl border border-border bg-surface/40 p-6">
                <h2 className="font-display text-lg font-semibold mb-4">Raw Transcript <span className="text-xs font-normal text-muted-foreground ml-2">(as transcribed — speaker-labeled, timestamped)</span></h2>
                {utterances.length > 0 ? (
                  <div className="space-y-3 max-h-[600px] overflow-y-auto pr-2">
                    {utterances.map((u) => (
                      <div key={u.id} className="flex gap-3">
                        <div className="shrink-0 pt-0.5">
                          <span className="inline-block bg-primary/10 text-primary text-xs font-medium px-2 py-0.5 rounded-full whitespace-nowrap">
                            {u.diarization_label ?? "Unknown"}
                          </span>
                          {u.start_seconds != null && (
                            <p className="text-xs text-muted-foreground text-center mt-0.5">
                              {formatSeconds(u.start_seconds)}
                            </p>
                          )}
                        </div>
                        <p className="text-sm leading-relaxed">{u.text}</p>
                      </div>
                    ))}
                  </div>
                ) : (
                  <div>
                    {a.raw_transcript?.raw_text ? (
                      <pre className="text-sm leading-relaxed whitespace-pre-wrap font-sans">
                        {a.raw_transcript.raw_text}
                      </pre>
                    ) : (
                      <p className="text-sm text-muted-foreground">
                        No speaker utterances found. This may be a caption-only transcription — check the AI Polished tab.
                      </p>
                    )}
                  </div>
                )}
              </div>
            )}

            {activeTab === "notes" && (
              <NotesTab analysis={a} onUpdate={fetchAnalysis} />
            )}

            {activeTab === "sentiment" && (
              <div className="rounded-xl border border-border bg-surface/40 p-6">
                <h2 className="font-display text-lg font-semibold mb-4">Sentiment Analysis</h2>
                {a.sentiment ? (
                  <div className="space-y-4">
                    <div className="flex items-center gap-3">
                      <span className="text-sm text-muted-foreground w-24">Overall</span>
                      <Badge className="capitalize">{a.sentiment.overall ?? "Unknown"}</Badge>
                    </div>
                    {a.sentiment.score != null && (
                      <div className="flex items-center gap-3">
                        <span className="text-sm text-muted-foreground w-24">Score</span>
                        <div className="flex items-center gap-2">
                          <div className="w-40 bg-muted rounded-full h-2">
                            <div
                              className="h-2 rounded-full bg-primary transition-all"
                              style={{ width: `${((a.sentiment.score + 1) / 2) * 100}%` }}
                            />
                          </div>
                          <span className="text-sm font-mono">{Number(a.sentiment.score).toFixed(2)}</span>
                        </div>
                      </div>
                    )}
                    {a.sentiment.tone && (
                      <div className="flex items-start gap-3">
                        <span className="text-sm text-muted-foreground w-24">Tone</span>
                        <span className="text-sm">{a.sentiment.tone}</span>
                      </div>
                    )}
                    {a.sentiment.key_emotions?.length > 0 && (
                      <div className="flex items-start gap-3">
                        <span className="text-sm text-muted-foreground w-24">Emotions</span>
                        <div className="flex flex-wrap gap-1">
                          {a.sentiment.key_emotions.map((e: string) => (
                            <Badge key={e} variant="secondary">{e}</Badge>
                          ))}
                        </div>
                      </div>
                    )}
                  </div>
                ) : (
                  <p className="text-sm text-muted-foreground">No sentiment data available.</p>
                )}
              </div>
            )}

            {activeTab === "chat" && (
              <AIChatPanel analysisId={a.id} onUpdate={fetchAnalysis} />
            )}
            {activeTab === "forensic" && (
              <div className="rounded-lg border p-6 space-y-6">
                <div>
                  <h3 className="font-semibold text-lg mb-1">Evidence Integrity</h3>
                  <div className="flex items-center gap-3">
                    <EvidenceBadge
                      analysisId={a.id}
                      evidenceHash={a.evidence_hash}
                      capturedAt={a.captured_at}
                    />
                    {a.evidence_hash && (
                      <span className="text-xs font-mono text-muted-foreground">
                        SHA-256: {a.evidence_hash.slice(0, 24)}…
                      </span>
                    )}
                  </div>
                  {a.captured_at && (
                    <p className="text-sm text-muted-foreground mt-2">
                      Captured: {new Date(a.captured_at).toLocaleString()}
                      {a.capture_metadata?.source && (
                        <> via <span className="font-medium">{a.capture_metadata.source}</span></>
                      )}
                    </p>
                  )}
                </div>

                <div>
                  <h3 className="font-semibold text-lg mb-3">Chain of Custody</h3>
                  <CustodyTimeline analysisId={a.id} />
                </div>

                <div className="flex gap-2">
                  <ForensicExportButton analysisId={a.id} title={a.title ?? "export"} />
                </div>
              </div>
            )}
          </>
        )}
      </main>
    </div>
  );
}
