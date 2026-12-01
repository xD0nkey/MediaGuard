import { useState } from "react";
import { Button } from "./components/ui/button";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "./components/ui/select";
import type { FilenameMatchMode } from "./types";

const MAX_BYTES = 128 * 1024;

type Destination = "filename" | "embed";

type Preview = {
  destination_label: string;
  match_mode: FilenameMatchMode | null;
  parsed_entries: number;
  ignored_empty: number;
  unique_phrases: number;
  duplicates_in_file: number;
  existing_duplicates: number;
  invalid_count: number;
  invalid: { phrase: string; reason: string }[];
  new_count: number;
  new_phrases: string[];
  current_count: number;
  max_count: number;
  remaining: number;
  projected_count: number;
  allowed: boolean;
  blocked_reason: string | null;
};

type Result = {
  added: number;
  existing_duplicates: number;
  duplicates_in_file: number;
};

const LABELS: Record<Destination, string> = {
  filename: "Blocked Filename Phrases",
  embed: "Blocked Embed Phrases",
};

function formatSize(bytes: number) {
  return bytes < 1024 ? `${bytes} B` : `${(bytes / 1024).toFixed(1)} KiB`;
}

async function failure(response: Response, fallback: string) {
  try {
    const error = (await response.json()) as {
      detail?: string;
      preview?: Preview;
    };
    return {
      message: typeof error.detail === "string" ? error.detail : fallback,
      preview: error.preview ?? null,
    };
  } catch {
    return { message: fallback, preview: null };
  }
}

export default function PhraseImport({
  destination,
  guildId,
  backendAvailable,
  onClose,
  onImported,
}: {
  destination: Destination;
  guildId: string;
  backendAvailable: boolean;
  onClose: () => void;
  onImported: () => void;
}) {
  const [text, setText] = useState("");
  const [file, setFile] = useState<{ name: string; size: number } | null>(null);
  const [matchMode, setMatchMode] = useState<FilenameMatchMode>("contains");
  const [preview, setPreview] = useState<Preview | null>(null);
  const [result, setResult] = useState<Result | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  function invalidate() {
    setPreview(null);
    setResult(null);
    setError("");
  }

  async function chooseFile(selected: File | undefined) {
    invalidate();
    if (!selected) return;
    if (!selected.name.toLowerCase().endsWith(".txt")) {
      setError("Choose a .txt file.");
      return;
    }
    if (selected.size > MAX_BYTES) {
      setError("The file is larger than the 128 KiB limit.");
      return;
    }
    try {
      const decoded = new TextDecoder("utf-8", { fatal: true }).decode(
        await selected.arrayBuffer(),
      );
      setFile({ name: selected.name, size: selected.size });
      setText(decoded);
    } catch {
      setError("The file is not valid UTF-8 text.");
    }
  }

  function body() {
    return JSON.stringify({
      guild_id: guildId,
      destination,
      text,
      ...(destination === "filename" ? { match_mode: matchMode } : {}),
    });
  }

  async function request(path: string, action: string) {
    return fetch(path, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-MediaGuard-Action": action,
      },
      body: body(),
    });
  }

  async function runPreview() {
    if (!backendAvailable || busy) return;
    if (new TextEncoder().encode(text).length > MAX_BYTES) {
      setError("The text is larger than the 128 KiB limit.");
      return;
    }
    setBusy(true);
    setError("");
    setResult(null);
    try {
      const response = await request(
        "/api/phrase-import/preview",
        "preview-phrase-import",
      );
      if (!response.ok) {
        const problem = await failure(response, "Could not preview import.");
        setPreview(null);
        setError(problem.message);
        return;
      }
      setPreview((await response.json()) as Preview);
    } catch {
      setError("Could not preview import.");
    } finally {
      setBusy(false);
    }
  }

  async function runImport() {
    if (!backendAvailable || busy || !preview?.allowed) return;
    setBusy(true);
    setError("");
    try {
      const response = await request("/api/phrase-import", "import-phrases");
      if (!response.ok) {
        const problem = await failure(response, "Could not import phrases.");
        setPreview(problem.preview);
        setError(problem.message);
        return;
      }
      setResult((await response.json()) as Result);
      setPreview(null);
      onImported();
    } catch {
      setError("Could not import phrases.");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="rule-editor phrase-import">
      <p>
        <strong>Import into {LABELS[destination]}</strong>
      </p>
      <p className="rules-intro">
        Upload a UTF-8 text file containing comma-separated phrases, for
        example: prohibitedword, blocked phrase, unwantedword. Commas separate
        phrases, so a phrase cannot contain a comma. Existing rules will be
        preserved and duplicate phrases will be skipped. Maximum 128 KiB.
        {destination === "filename" &&
          " Select the matching mode for newly imported phrases. Existing rules will retain their current matching mode."}
      </p>
      <div className="rule-fields">
        <label>
          Text file
          <input
            type="file"
            accept=".txt,text/plain"
            disabled={!backendAvailable || busy}
            onChange={(event) => {
              void chooseFile(event.target.files?.[0]);
              event.target.value = "";
            }}
          />
        </label>
        {destination === "filename" && (
          <label>
            Match
            <Select
              value={matchMode}
              disabled={!backendAvailable || busy}
              onValueChange={(value) => {
                setMatchMode(value as FilenameMatchMode);
                invalidate();
              }}
            >
              <SelectTrigger
                aria-label="Match mode for imported phrases"
                className="w-36"
                size="sm"
              >
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="contains">Contains</SelectItem>
                <SelectItem value="whole_word">Whole Word</SelectItem>
              </SelectContent>
            </Select>
          </label>
        )}
      </div>
      {file && (
        <p className="rules-state">
          {file.name} · {formatSize(file.size)}
        </p>
      )}
      <label className="import-text">
        Phrases
        <textarea
          value={text}
          rows={5}
          disabled={!backendAvailable || busy}
          onChange={(event) => {
            setText(event.target.value);
            invalidate();
          }}
          placeholder="prohibitedword, blocked phrase, unwantedword"
        />
      </label>
      {preview && (
        <div className="import-preview" role="status">
          <p>
            Parsed entries: {preview.parsed_entries} · New phrases:{" "}
            {preview.new_count} · Existing duplicates:{" "}
            {preview.existing_duplicates} · Duplicates in file:{" "}
            {preview.duplicates_in_file} · Empty entries ignored:{" "}
            {preview.ignored_empty} · Invalid phrases: {preview.invalid_count}
          </p>
          <p>
            Rules: {preview.current_count} of {preview.max_count} used ·{" "}
            {preview.remaining} remaining · {preview.projected_count} after
            import
          </p>
          {preview.new_phrases.length > 0 && (
            <p>
              New: {preview.new_phrases.join(", ")}
              {preview.new_count > preview.new_phrases.length &&
                ` and ${preview.new_count - preview.new_phrases.length} more`}
            </p>
          )}
          {preview.invalid.length > 0 && (
            <ul className="import-invalid">
              {preview.invalid.map((item, index) => (
                <li key={index}>
                  “{item.phrase}”: {item.reason}
                </li>
              ))}
              {preview.invalid_count > preview.invalid.length && (
                <li>
                  and {preview.invalid_count - preview.invalid.length} more
                </li>
              )}
            </ul>
          )}
          {!preview.allowed && preview.blocked_reason && (
            <p className="save-error">{preview.blocked_reason}</p>
          )}
        </div>
      )}
      {result && (
        <p className="rules-feedback" role="status">
          Import complete. Added: {result.added} · Skipped existing duplicates:{" "}
          {result.existing_duplicates} · Skipped duplicates in file:{" "}
          {result.duplicates_in_file}
        </p>
      )}
      {error && (
        <p className="save-error" role="alert">
          {error}
        </p>
      )}
      <div className="rule-editor-actions">
        <Button
          type="button"
          variant="outline"
          size="sm"
          disabled={!backendAvailable || busy || !text.trim()}
          onClick={() => void runPreview()}
        >
          {busy && !preview ? "Checking…" : "Preview"}
        </Button>
        <Button
          type="button"
          size="sm"
          disabled={
            !backendAvailable || busy || !preview?.allowed || !preview.new_count
          }
          onClick={() => void runImport()}
        >
          {busy && preview
            ? "Importing…"
            : `Import ${preview?.new_count ?? 0} phrase${preview?.new_count === 1 ? "" : "s"}`}
        </Button>
        <Button
          type="button"
          variant="ghost"
          size="sm"
          disabled={busy}
          onClick={onClose}
        >
          {result ? "Close" : "Cancel"}
        </Button>
      </div>
    </div>
  );
}
