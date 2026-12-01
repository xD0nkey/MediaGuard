import { useEffect, useState } from "react";
import { Badge } from "./components/ui/badge";
import { Button } from "./components/ui/button";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "./components/ui/select";
import { Switch } from "./components/ui/switch";
import type {
  Guild,
  ModerationMode,
  Protection,
  ProtectionDraft,
  UnresolvedAction,
} from "./types";
import EmbedRules from "./EmbedRules";
import FilenameProtection from "./FilenameProtection";

function draftOf(value: Protection): ProtectionDraft {
  return {
    enabled: value.enabled,
    channel_ids: value.channel_ids,
    notifications_enabled: value.notifications_enabled,
    detection_channel_id: value.detection_channel_id,
    exempt_role_ids: value.exempt_role_ids,
    unresolved_action: value.unresolved_action,
    moderation_mode: value.moderation_mode,
  };
}

function comparable(value: ProtectionDraft) {
  return JSON.stringify({
    ...value,
    channel_ids: [...value.channel_ids].sort(),
    exempt_role_ids: [...value.exempt_role_ids].sort(),
  });
}

export default function ProtectionPage({
  discordState,
  backendAvailable,
  onContextChange,
}: {
  discordState: string;
  backendAvailable: boolean;
  onContextChange: (value: {
    server: string | null;
    enabled: boolean | null;
  }) => void;
}) {
  const [guilds, setGuilds] = useState<Guild[]>([]);
  const [guildId, setGuildId] = useState("");
  const [saved, setSaved] = useState<Protection | null>(null);
  const [draft, setDraft] = useState<ProtectionDraft | null>(null);
  const [channelMode, setChannelMode] = useState<"all" | "selected">("all");
  const [loadAttempt, setLoadAttempt] = useState(0);
  const [saving, setSaving] = useState(false);
  const [feedback, setFeedback] = useState<{
    kind: "error" | "success";
    text: string;
  } | null>(null);

  async function refreshGuilds() {
    try {
      const response = await fetch("/api/guilds");
      if (!response.ok) throw new Error();
      const available = (await response.json()) as Guild[];
      setGuilds(available);
      setGuildId((current) =>
        available.some((item) => item.id === current)
          ? current
          : (available[0]?.id ?? ""),
      );
    } catch {
      setFeedback({
        kind: "error",
        text: "Could not load connected servers. Try refreshing channels.",
      });
    }
  }

  useEffect(() => {
    if (!backendAvailable) return;
    void refreshGuilds();
  }, [discordState, backendAvailable]);

  useEffect(() => {
    if (!guildId) return;
    const controller = new AbortController();
    setSaved(null);
    setDraft(null);
    setFeedback(null);
    void fetch(`/api/protection?guild_id=${encodeURIComponent(guildId)}`, {
      signal: controller.signal,
    })
      .then(async (response) => {
        if (!response.ok) throw new Error();
        const value = (await response.json()) as Protection;
        setSaved(value);
        setDraft(draftOf(value));
        setChannelMode(value.channel_ids.length ? "selected" : "all");
      })
      .catch(() => {
        if (!controller.signal.aborted)
          setFeedback({
            kind: "error",
            text: "Could not load protection settings for this server.",
          });
      });
    return () => controller.abort();
  }, [guildId, loadAttempt]);

  const guild = guilds.find((item) => item.id === guildId);
  useEffect(() => {
    onContextChange({
      server: guild?.name ?? null,
      enabled: saved?.enabled ?? null,
    });
  }, [guild?.name, guildId, saved, onContextChange]);
  const protectedChannels =
    guild?.channels.filter((item) => item.can_protect) ?? [];
  const detectionChannels =
    guild?.channels.filter((item) => item.can_notify) ?? [];
  const savedMode = saved?.channel_ids.length ? "selected" : "all";
  const dirty = Boolean(
    draft &&
    saved &&
    (channelMode !== savedMode ||
      comparable(draft) !== comparable(draftOf(saved))),
  );
  const exemptRoles = guild?.roles ?? [];
  const missingRoles = draft?.exempt_role_ids.some(
    (id) => !exemptRoles.some((role) => role.id === id),
  );
  const missingChannels = draft?.channel_ids.some(
    (id) => !protectedChannels.some((channel) => channel.id === id),
  );
  const missingDetectionChannel = Boolean(
    draft?.detection_channel_id &&
    !detectionChannels.some(
      (channel) => channel.id === draft.detection_channel_id,
    ),
  );

  function update(changes: Partial<ProtectionDraft>) {
    setDraft((current) => current && { ...current, ...changes });
    setFeedback(null);
  }

  async function saveChanges(event: React.FormEvent) {
    event.preventDefault();
    if (!backendAvailable || !draft || !guild || !dirty) return;
    if (channelMode === "selected" && !draft.channel_ids.length) {
      setFeedback({
        kind: "error",
        text: "Select at least one protected channel.",
      });
      return;
    }
    if (draft.notifications_enabled && !draft.detection_channel_id) {
      setFeedback({ kind: "error", text: "Select a Detection channel." });
      return;
    }
    if (
      draft.enabled &&
      draft.moderation_mode === "warn_only" &&
      !draft.notifications_enabled
    ) {
      setFeedback({
        kind: "error",
        text: "Warn / Log Only requires Detection notifications.",
      });
      return;
    }
    if (
      saved?.moderation_mode === "warn_only" &&
      draft.moderation_mode === "auto_delete" &&
      !window.confirm(
        "Enable Auto Delete? Qualifying messages will begin being deleted automatically.",
      )
    ) {
      return;
    }
    setSaving(true);
    setFeedback(null);
    try {
      const response = await fetch("/api/protection", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-MediaGuard-Action": "save-protection",
        },
        body: JSON.stringify({
          guild_id: guild.id,
          ...draft,
          channel_ids: channelMode === "all" ? [] : draft.channel_ids,
        }),
      });
      if (!response.ok) {
        const error = (await response.json()) as { detail?: string };
        throw new Error(
          typeof error.detail === "string"
            ? error.detail
            : "Could not save protection settings.",
        );
      }
      const value = (await response.json()) as Protection;
      setSaved(value);
      setDraft(draftOf(value));
      setChannelMode(value.channel_ids.length ? "selected" : "all");
      setFeedback({ kind: "success", text: "Protection settings saved." });
    } catch (error) {
      setFeedback({
        kind: "error",
        text:
          error instanceof Error
            ? error.message
            : "Could not save protection settings.",
      });
    } finally {
      setSaving(false);
    }
  }

  return (
    <section className="protection-column" aria-labelledby="protection-heading">
      <div className="column-heading">
        <h1 id="protection-heading">Protection</h1>
      </div>
      <div className="page-toolbar">
        <div className="guild-picker">
          <label id="guild-label">Server</label>
          <Select
            value={guildId || undefined}
            onValueChange={(value) => {
              setGuildId(value);
              setSaved(null);
              setDraft(null);
            }}
            disabled={!backendAvailable || !guilds.length}
          >
            <SelectTrigger
              aria-labelledby="guild-label"
              className="w-full min-w-0 sm:w-64"
            >
              <SelectValue placeholder="No connected server" />
            </SelectTrigger>
            <SelectContent>
              {guilds.map((item) => (
                <SelectItem key={item.id} value={item.id}>
                  {item.name}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </div>
        <Button
          type="button"
          variant="outline"
          size="sm"
          disabled={!backendAvailable}
          onClick={() => {
            void refreshGuilds();
            setLoadAttempt((attempt) => attempt + 1);
          }}
        >
          Refresh channels
        </Button>
      </div>

      {!backendAvailable ? null : !guild ? (
        <div className="empty-state">
          Connect the MediaGuard bot to a server to configure protection. Saved
          settings remain in place while it is offline.
        </div>
      ) : !draft || !saved ? (
        <div className="empty-state">
          {feedback?.kind === "error" ? (
            <>
              <p>{feedback.text}</p>
              <Button
                type="button"
                variant="outline"
                size="sm"
                onClick={() => setLoadAttempt((attempt) => attempt + 1)}
              >
                Retry
              </Button>
            </>
          ) : (
            "Loading protection settings…"
          )}
        </div>
      ) : (
        <>
          <form onSubmit={(event) => void saveChanges(event)}>
            <div className="form-stack">
              <section className="form-section">
                <h2>Message protection</h2>
                <div className="setting-row">
                  <div>
                    <p>
                      {draft.moderation_mode === "warn_only"
                        ? "Report confirmed audio or blocked embed phrases without deleting messages."
                        : "Delete messages with confirmed audio or a blocked embed phrase."}
                    </p>
                  </div>
                  <Switch
                    aria-label="Protection enabled"
                    checked={draft.enabled}
                    disabled={!backendAvailable}
                    onCheckedChange={(enabled) => update({ enabled })}
                  />
                </div>
                <div className="setting-row channel-setting">
                  <div>
                    <strong>Protected channels</strong>
                    <p>
                      All relevant channels includes accessible guild text
                      channels.
                    </p>
                  </div>
                  <div
                    className="channel-mode"
                    role="radiogroup"
                    aria-label="Protected channels"
                  >
                    <label>
                      <input
                        type="radio"
                        name="channel-mode"
                        checked={channelMode === "all"}
                        disabled={!backendAvailable}
                        onChange={() => {
                          setChannelMode("all");
                          update({ channel_ids: [] });
                        }}
                      />
                      All relevant channels
                    </label>
                    <label>
                      <input
                        type="radio"
                        name="channel-mode"
                        checked={channelMode === "selected"}
                        disabled={!backendAvailable}
                        onChange={() => {
                          setChannelMode("selected");
                          setFeedback(null);
                        }}
                      />
                      Selected channels
                    </label>
                  </div>
                </div>
                {channelMode === "selected" && (
                  <div className="channel-options">
                    {protectedChannels.length ? (
                      protectedChannels.map((channel) => (
                        <label key={channel.id}>
                          <input
                            type="checkbox"
                            checked={draft.channel_ids.includes(channel.id)}
                            disabled={!backendAvailable}
                            onChange={(event) =>
                              update({
                                channel_ids: event.target.checked
                                  ? [...draft.channel_ids, channel.id]
                                  : draft.channel_ids.filter(
                                      (id) => id !== channel.id,
                                    ),
                              })
                            }
                          />
                          <span>#{channel.name}</span>
                        </label>
                      ))
                    ) : (
                      <p>
                        No accessible text channels are available for
                        protection.
                      </p>
                    )}
                    {missingChannels && (
                      <p className="field-error">
                        A saved channel is no longer available. Select
                        accessible channels before saving.
                      </p>
                    )}
                  </div>
                )}
                <div className="setting-row channel-setting">
                  <div>
                    <strong id="exempt-roles-label">
                      Exempt roles (audio and filenames)
                    </strong>
                    <p>
                      Audio and filename matches from members with these roles
                      are not moderated. Blocked embed phrases still apply.
                    </p>
                  </div>
                </div>
                <div
                  className="channel-options"
                  role="group"
                  aria-labelledby="exempt-roles-label"
                >
                  {exemptRoles.length ? (
                    exemptRoles.map((role) => (
                      <label key={role.id}>
                        <input
                          type="checkbox"
                          checked={draft.exempt_role_ids.includes(role.id)}
                          disabled={!backendAvailable}
                          onChange={(event) =>
                            update({
                              exempt_role_ids: event.target.checked
                                ? [...draft.exempt_role_ids, role.id]
                                : draft.exempt_role_ids.filter(
                                    (id) => id !== role.id,
                                  ),
                            })
                          }
                        />
                        <span>@{role.name}</span>
                      </label>
                    ))
                  ) : (
                    <p>No roles are available in this server.</p>
                  )}
                  {missingRoles && (
                    <p className="field-error">
                      A saved role no longer exists.{" "}
                      <Button
                        type="button"
                        variant="outline"
                        size="sm"
                        onClick={() =>
                          update({
                            exempt_role_ids: draft.exempt_role_ids.filter(
                              (id) =>
                                exemptRoles.some((role) => role.id === id),
                            ),
                          })
                        }
                      >
                        Remove unavailable roles
                      </Button>
                    </p>
                  )}
                </div>
                <div className="setting-row">
                  <div>
                    <strong>Moderation mode</strong>
                    <p>
                      Warn / Log Only reports matches and keeps the original
                      message. Auto Delete removes matching messages
                      automatically.
                    </p>
                  </div>
                  <Select
                    value={draft.moderation_mode}
                    onValueChange={(value) =>
                      update({ moderation_mode: value as ModerationMode })
                    }
                    disabled={!backendAvailable}
                  >
                    <SelectTrigger
                      aria-label="Moderation mode"
                      className="w-full min-w-0 sm:w-64"
                    >
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      <SelectItem value="warn_only">Warn / Log Only</SelectItem>
                      <SelectItem value="auto_delete">Auto Delete</SelectItem>
                    </SelectContent>
                  </Select>
                </div>
                <div className="setting-row">
                  <div>
                    <strong>When audio can't be confirmed</strong>
                    <p>
                      Inconclusive messages are never deleted. Reporting posts a
                      notice in the Detection channel when notifications are on.
                    </p>
                  </div>
                  <Select
                    value={draft.unresolved_action}
                    onValueChange={(value) =>
                      update({ unresolved_action: value as UnresolvedAction })
                    }
                    disabled={!backendAvailable}
                  >
                    <SelectTrigger
                      aria-label="When audio can't be confirmed"
                      className="w-full min-w-0 sm:w-64"
                    >
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      <SelectItem value="allow">Allow (log only)</SelectItem>
                      <SelectItem value="report">
                        Report to Detection channel
                      </SelectItem>
                    </SelectContent>
                  </Select>
                </div>
              </section>

              <section className="form-section">
                <h2>Detection notifications</h2>
                <div className="setting-row">
                  <div>
                    <p>
                      One informational embed after a confirmed detection. Warn
                      / Log Only requires this to be on. Detected content is
                      never reposted.
                    </p>
                  </div>
                  <Switch
                    aria-label="Detection notifications enabled"
                    checked={draft.notifications_enabled}
                    disabled={!backendAvailable}
                    onCheckedChange={(enabled) =>
                      update({
                        notifications_enabled: enabled,
                        detection_channel_id: enabled
                          ? draft.detection_channel_id
                          : null,
                      })
                    }
                  />
                </div>
                <div className="setting-row">
                  <div>
                    <strong>Detection channel</strong>
                    <p>Choose a channel where MediaGuard can send messages.</p>
                  </div>
                  <Select
                    value={draft.detection_channel_id ?? "none"}
                    onValueChange={(value) =>
                      update({
                        detection_channel_id: value === "none" ? null : value,
                      })
                    }
                    disabled={!backendAvailable || !draft.notifications_enabled}
                  >
                    <SelectTrigger
                      aria-label="Detection channel"
                      className="w-full min-w-0 sm:w-64"
                    >
                      <SelectValue placeholder="Select channel" />
                    </SelectTrigger>
                    <SelectContent>
                      <SelectItem value="none">Select channel</SelectItem>
                      {detectionChannels.map((channel) => (
                        <SelectItem key={channel.id} value={channel.id}>
                          #{channel.name}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                </div>
                {missingDetectionChannel && (
                  <p className="field-error">
                    The saved Detection channel is no longer available.
                  </p>
                )}
              </section>

              <section className="form-section">
                <h2>Detected audio</h2>
                <div className="media-list">
                  {saved.media_types.map((type) => (
                    <Badge key={type} variant="outline">
                      {type}
                    </Badge>
                  ))}
                </div>
              </section>
            </div>
            <div className="save-bar">
              <span
                aria-live="polite"
                className={
                  feedback?.kind === "error" ? "save-error" : "save-feedback"
                }
              >
                {feedback?.text || (dirty ? "Unsaved changes" : "Saved")}
              </span>
              <Button
                type="submit"
                disabled={
                  !dirty ||
                  !backendAvailable ||
                  saving ||
                  !!missingChannels ||
                  !!missingRoles ||
                  !!missingDetectionChannel
                }
              >
                {saving ? "Saving…" : "Save changes"}
              </Button>
            </div>
          </form>
          <FilenameProtection
            key={guildId}
            guildId={guildId}
            initialEnabled={saved.filename_protection_enabled}
            protectionEnabled={saved.enabled}
            moderationMode={saved.moderation_mode}
            backendAvailable={backendAvailable}
          />
          <EmbedRules
            guildId={guildId}
            protectionEnabled={draft.enabled}
            backendAvailable={backendAvailable}
          />
        </>
      )}
    </section>
  );
}
