import { useEffect, useRef, useState } from "react";
import { Button } from "./components/ui/button";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "./components/ui/select";
import { Switch } from "./components/ui/switch";
import PhraseImport from "./PhraseImport";
import type { FilenameMatchMode, FilenameRule, ModerationMode } from "./types";

const MATCH_MODES: Record<
  FilenameMatchMode,
  { label: string; description: string }
> = {
  contains: {
    label: "Contains",
    description:
      "Matches the phrase anywhere in the filename, including inside longer words and filenames with extra letters or numbers. Broad phrases can cause false positives.",
  },
  whole_word: {
    label: "Whole Word",
    description:
      "Matches complete words only. Reduces unintended matches inside longer words.",
  },
};

function MatchModeSelect({
  value,
  label,
  disabled,
  onChange,
}: {
  value: FilenameMatchMode;
  label: string;
  disabled: boolean;
  onChange: (value: FilenameMatchMode) => void;
}) {
  return (
    <Select
      value={value}
      disabled={disabled}
      onValueChange={(next) => onChange(next as FilenameMatchMode)}
    >
      <SelectTrigger aria-label={label} className="w-36" size="sm">
        <SelectValue />
      </SelectTrigger>
      <SelectContent>
        {Object.entries(MATCH_MODES).map(([key, mode]) => (
          <SelectItem key={key} value={key}>
            {mode.label}
          </SelectItem>
        ))}
      </SelectContent>
    </Select>
  );
}

function errorText(error: unknown) {
  return error instanceof Error ? error.message : "Could not save the phrase.";
}

async function failure(response: Response, fallback: string) {
  try {
    const error = (await response.json()) as { detail?: string };
    return new Error(error.detail || fallback);
  } catch {
    return new Error(fallback);
  }
}

export default function FilenameProtection({
  guildId,
  initialEnabled,
  protectionEnabled,
  moderationMode,
  backendAvailable,
}: {
  guildId: string;
  initialEnabled: boolean;
  protectionEnabled: boolean;
  moderationMode: ModerationMode;
  backendAvailable: boolean;
}) {
  const [enabled, setEnabled] = useState(initialEnabled);
  const [rules, setRules] = useState<FilenameRule[]>([]);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [phrase, setPhrase] = useState("");
  const [matchMode, setMatchMode] = useState<FilenameMatchMode>("contains");
  const [deleting, setDeleting] = useState<string | null>(null);
  const [feedback, setFeedback] = useState("");
  const [importing, setImporting] = useState(false);
  const [reload, setReload] = useState(0);
  const [query, setQuery] = useState("");
  const activeGuild = useRef(guildId);
  activeGuild.current = guildId;

  useEffect(() => {
    const controller = new AbortController();
    void fetch(`/api/filename-rules?guild_id=${encodeURIComponent(guildId)}`, {
      signal: controller.signal,
    })
      .then(async (response) => {
        if (!response.ok) throw new Error("Could not load filename phrases.");
        const loaded = (await response.json()) as FilenameRule[];
        if (!controller.signal.aborted) {
          setRules(loaded);
          setLoading(false);
        }
      })
      .catch((error) => {
        if (!controller.signal.aborted) {
          setFeedback(errorText(error));
          setLoading(false);
        }
      });
    return () => controller.abort();
  }, [guildId, reload]);

  async function run(action: () => Promise<string>) {
    if (!backendAvailable || busy) return;
    setBusy(true);
    setFeedback("");
    try {
      const message = await action();
      if (activeGuild.current === guildId) setFeedback(message);
    } catch (error) {
      if (activeGuild.current === guildId) setFeedback(errorText(error));
    } finally {
      setBusy(false);
    }
  }

  function toggleProtection(value: boolean) {
    void run(async () => {
      const response = await fetch("/api/filename-protection", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-MediaGuard-Action": "save-filename-protection",
        },
        body: JSON.stringify({ guild_id: guildId, enabled: value }),
      });
      if (!response.ok)
        throw await failure(response, "Could not update filename protection.");
      const saved = (await response.json()) as {
        filename_protection_enabled: boolean;
      };
      if (activeGuild.current === guildId)
        setEnabled(saved.filename_protection_enabled);
      return value
        ? "Filename protection enabled."
        : "Filename protection disabled.";
    });
  }

  async function persist(value: {
    rule_id?: string;
    phrase: string;
    enabled: boolean;
    match_mode: FilenameMatchMode;
  }) {
    const response = await fetch(
      value.rule_id
        ? `/api/filename-rules/${value.rule_id}`
        : "/api/filename-rules",
      {
        method: value.rule_id ? "PUT" : "POST",
        headers: {
          "Content-Type": "application/json",
          "X-MediaGuard-Action": "save-filename-rule",
        },
        body: JSON.stringify({
          guild_id: guildId,
          phrase: value.phrase.trim(),
          enabled: value.enabled,
          match_mode: value.match_mode,
        }),
      },
    );
    if (!response.ok)
      throw await failure(response, "Could not save the phrase.");
    const saved = (await response.json()) as FilenameRule;
    if (activeGuild.current === guildId)
      setRules((current) =>
        value.rule_id
          ? current.map((item) =>
              item.rule_id === saved.rule_id ? saved : item,
            )
          : [...current, saved],
      );
  }

  function add() {
    if (!phrase.trim()) {
      setFeedback("Enter a filename phrase.");
      return;
    }
    void run(async () => {
      await persist({ phrase, enabled: true, match_mode: matchMode });
      if (activeGuild.current === guildId) setPhrase("");
      return `Filename phrase added with ${MATCH_MODES[matchMode].label} matching.`;
    });
  }

  function remove(ruleId: string) {
    void run(async () => {
      const response = await fetch(
        `/api/filename-rules/${ruleId}?guild_id=${encodeURIComponent(guildId)}`,
        {
          method: "DELETE",
          headers: { "X-MediaGuard-Action": "delete-filename-rule" },
        },
      );
      if (!response.ok) throw new Error("Could not delete the phrase.");
      if (activeGuild.current === guildId) {
        setRules((current) =>
          current.filter((item) => item.rule_id !== ruleId),
        );
        setDeleting(null);
      }
      return "Filename phrase deleted.";
    });
  }

  const active = rules.filter((item) => item.enabled).length;
  const status = !enabled
    ? "Disabled"
    : !active
      ? "Enabled, but no active filename phrases. Nothing is checked yet."
      : !protectionEnabled
        ? `Enabled with ${active} active phrase${active === 1 ? "" : "s"}, inactive while message protection is off.`
        : `Enabled with ${active} active phrase${active === 1 ? "" : "s"}.`;

  return (
    <section className="form-section embed-rules-section">
      <div className="section-heading-line">
        <h2>Filename Protection</h2>
        <Button
          type="button"
          variant="outline"
          size="sm"
          disabled={!backendAvailable || loading || importing}
          onClick={() => setImporting(true)}
        >
          Import
        </Button>
      </div>
      {importing && (
        <PhraseImport
          destination="filename"
          guildId={guildId}
          backendAvailable={backendAvailable}
          onClose={() => setImporting(false)}
          onImported={() => setReload((value) => value + 1)}
        />
      )}
      <div className="setting-row">
        <div>
          <p>
            Inspect attachment filenames for prohibited words and phrases,
            regardless of file type.
          </p>
        </div>
        <Switch
          aria-label="Filename protection enabled"
          checked={enabled}
          disabled={!backendAvailable || busy}
          onCheckedChange={toggleProtection}
        />
      </div>
      <p className="rules-intro">
        Applies to every attachment type and only reads the filename, so nothing
        is downloaded. Matches use the server moderation mode (
        {moderationMode === "warn_only" ? "Warn / Log Only" : "Auto Delete"})
        and respect protected channels and exempt roles. Ordinary message text
        is not checked; only attachment filenames, file embeds, file components,
        and Discord attachment links are. This list is separate from blocked
        embed phrases.
      </p>
      <p className="rules-state" role="status">
        Status: {status}
      </p>
      {rules.length > 10 && (
        <input
          className="rules-filter"
          type="search"
          value={query}
          onChange={(event) => setQuery(event.target.value)}
          placeholder="Filter phrases"
          aria-label="Filter phrases"
        />
      )}
      {loading ? (
        <p className="rules-state">Loading filename phrases…</p>
      ) : !rules.length ? (
        <p className="rules-state">
          No filename phrases configured. Add a word or phrase to start checking
          filenames.
        </p>
      ) : (
        <div className="rules-list">
          {rules
            .filter((item) =>
              item.phrase.toLowerCase().includes(query.trim().toLowerCase()),
            )
            .map((item) => (
              <div className="rule-row" key={item.rule_id}>
                <div className="rule-copy">
                  <strong>“{item.phrase}”</strong>
                  <span>{MATCH_MODES[item.match_mode].label}</span>
                </div>
                {deleting === item.rule_id ? (
                  <div className="rule-actions">
                    <span>Delete this phrase?</span>
                    <Button
                      type="button"
                      variant="ghost"
                      size="sm"
                      onClick={() => setDeleting(null)}
                    >
                      Cancel
                    </Button>
                    <Button
                      type="button"
                      variant="outline"
                      size="sm"
                      disabled={!backendAvailable || busy}
                      onClick={() => remove(item.rule_id)}
                    >
                      Delete
                    </Button>
                  </div>
                ) : (
                  <div className="rule-actions">
                    <Switch
                      aria-label={`${item.enabled ? "Disable" : "Enable"} ${item.phrase}`}
                      checked={item.enabled}
                      disabled={!backendAvailable || busy}
                      onCheckedChange={(value) =>
                        void run(async () => {
                          await persist({ ...item, enabled: value });
                          return value
                            ? "Filename phrase enabled."
                            : "Filename phrase disabled.";
                        })
                      }
                    />
                    <span>{item.enabled ? "Enabled" : "Disabled"}</span>
                    <MatchModeSelect
                      value={item.match_mode}
                      label={`Match mode for ${item.phrase}`}
                      disabled={!backendAvailable || busy}
                      onChange={(mode) =>
                        void run(async () => {
                          await persist({ ...item, match_mode: mode });
                          return `Filename phrase now uses ${MATCH_MODES[mode].label} matching.`;
                        })
                      }
                    />
                    <Button
                      type="button"
                      variant="ghost"
                      size="sm"
                      disabled={!backendAvailable || busy}
                      onClick={() => setDeleting(item.rule_id)}
                    >
                      Delete
                    </Button>
                  </div>
                )}
              </div>
            ))}
        </div>
      )}
      <div className="rule-editor">
        <div className="rule-fields">
          <label>
            Filename phrase
            <input
              value={phrase}
              disabled={!backendAvailable || loading || rules.length >= 500}
              maxLength={160}
              onChange={(event) => setPhrase(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === "Enter") {
                  event.preventDefault();
                  add();
                }
              }}
              placeholder="Word or phrase to block in filenames"
            />
          </label>
          <label>
            Match
            <MatchModeSelect
              value={matchMode}
              label="Match mode for new phrase"
              disabled={!backendAvailable || loading}
              onChange={setMatchMode}
            />
          </label>
        </div>
        <p className="rules-intro">{MATCH_MODES[matchMode].description}</p>
        <div className="rule-editor-actions">
          <Button
            type="button"
            size="sm"
            disabled={
              !backendAvailable || busy || loading || rules.length >= 500
            }
            onClick={add}
          >
            {busy ? "Saving…" : "Add phrase"}
          </Button>
        </div>
      </div>
      {feedback && (
        <p className="rules-feedback" role="status">
          {feedback}
        </p>
      )}
    </section>
  );
}
