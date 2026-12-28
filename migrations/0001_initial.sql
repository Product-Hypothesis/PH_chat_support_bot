-- 0001 初期の表（仕様 .plan/08_data_model.md §2）
-- 規則：このファイルに BEGIN / COMMIT を書かない（移行の実行側が 1 トランザクションで包む）。
-- schema_version は移行の実行側が作る。

CREATE TABLE kv_state (
    key         TEXT PRIMARY KEY,
    value       TEXT,
    updated_at  INTEGER NOT NULL
);

CREATE TABLE conversations (
    id           INTEGER PRIMARY KEY,
    guild_id     TEXT NOT NULL,
    channel_id   TEXT NOT NULL,
    user_id      TEXT NOT NULL,
    audience     TEXT NOT NULL CHECK (audience IN ('ephemeral', 'public')),
    model        TEXT,
    status       TEXT NOT NULL CHECK (status IN ('active', 'closed', 'expired')),
    context_json TEXT NOT NULL DEFAULT '{}',
    created_at   INTEGER NOT NULL,
    updated_at   INTEGER NOT NULL,
    expires_at   INTEGER NOT NULL
);
CREATE UNIQUE INDEX conversations_active_uq
    ON conversations (channel_id, user_id, audience) WHERE status = 'active';

CREATE TABLE conversation_messages (
    id              INTEGER PRIMARY KEY,
    conversation_id INTEGER NOT NULL REFERENCES conversations (id) ON DELETE CASCADE,
    seq             INTEGER NOT NULL,
    role            TEXT NOT NULL,
    content_json    TEXT NOT NULL,
    created_at      INTEGER NOT NULL,
    UNIQUE (conversation_id, seq)
);

CREATE TABLE proposals (
    id              INTEGER PRIMARY KEY,
    conversation_id INTEGER REFERENCES conversations (id) ON DELETE SET NULL,
    user_id         TEXT NOT NULL,
    kind            TEXT NOT NULL,
    payload_json    TEXT NOT NULL,
    status          TEXT NOT NULL
        CHECK (status IN ('pending', 'executing', 'done', 'failed', 'expired', 'cancelled')),
    step            INTEGER NOT NULL DEFAULT 0,
    result_json     TEXT,
    created_at      INTEGER NOT NULL,
    expires_at      INTEGER NOT NULL,
    executed_at     INTEGER
);

CREATE TABLE events (
    id                          INTEGER PRIMARY KEY,
    proposal_id                 INTEGER NOT NULL UNIQUE REFERENCES proposals (id),
    guild_id                    TEXT NOT NULL,
    activity_id                 TEXT NOT NULL,
    kind                        TEXT NOT NULL CHECK (kind IN ('poll', 'attendance_only')),
    title                       TEXT NOT NULL,
    notes                       TEXT,
    forum_channel_id            TEXT NOT NULL,
    thread_id                   TEXT,
    starter_message_id          TEXT,
    poll_panel_message_id       TEXT,
    attendance_panel_message_id TEXT,
    creator_id                  TEXT NOT NULL,
    status                      TEXT NOT NULL
        CHECK (status IN ('creating', 'polling', 'confirmed', 'closed', 'expired', 'cancelled')),
    poll_deadline_at            INTEGER,
    attendance_deadline_at      INTEGER,
    confirmed_slot_id           INTEGER,
    starts_at                   INTEGER,
    reminders_enabled           INTEGER NOT NULL DEFAULT 1 CHECK (reminders_enabled IN (0, 1)),
    poll_panel_dirty_at         INTEGER,
    attendance_panel_dirty_at   INTEGER,
    version                     INTEGER NOT NULL DEFAULT 0,
    created_at                  INTEGER NOT NULL,
    updated_at                  INTEGER NOT NULL,
    ended_at                    INTEGER
);
CREATE INDEX events_status_idx ON events (status);

CREATE TABLE event_slots (
    id        INTEGER PRIMARY KEY,
    event_id  INTEGER NOT NULL REFERENCES events (id) ON DELETE CASCADE,
    position  INTEGER NOT NULL,
    starts_at INTEGER NOT NULL,
    ends_at   INTEGER,
    UNIQUE (event_id, position)
);

CREATE TABLE event_target_roles (
    event_id INTEGER NOT NULL REFERENCES events (id) ON DELETE CASCADE,
    role_id  TEXT NOT NULL,
    PRIMARY KEY (event_id, role_id)
);

CREATE TABLE event_targets (
    event_id       INTEGER NOT NULL REFERENCES events (id) ON DELETE CASCADE,
    user_id        TEXT NOT NULL,
    source         TEXT NOT NULL CHECK (source IN ('role', 'manual')),
    active         INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    added_at       INTEGER NOT NULL,
    removed_at     INTEGER,
    removed_reason TEXT CHECK (removed_reason IN ('left_guild', 'manual', 'role_resync')),
    PRIMARY KEY (event_id, user_id)
);

CREATE TABLE slot_responses (
    slot_id    INTEGER NOT NULL REFERENCES event_slots (id) ON DELETE CASCADE,
    user_id    TEXT NOT NULL,
    answer     TEXT NOT NULL CHECK (answer IN ('yes', 'maybe', 'no')),
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (slot_id, user_id)
);

CREATE TABLE attendance_responses (
    event_id   INTEGER NOT NULL REFERENCES events (id) ON DELETE CASCADE,
    user_id    TEXT NOT NULL,
    answer     TEXT NOT NULL CHECK (answer IN ('attend', 'absent', 'undecided')),
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (event_id, user_id)
);

CREATE TABLE notifications (
    id               INTEGER PRIMARY KEY,
    event_id         INTEGER NOT NULL REFERENCES events (id) ON DELETE CASCADE,
    kind             TEXT NOT NULL,
    scheduled_at     INTEGER NOT NULL,
    status           TEXT NOT NULL
        CHECK (status IN ('scheduled', 'sending', 'sent', 'skipped', 'failed', 'cancelled')),
    attempts         INTEGER NOT NULL DEFAULT 0,
    first_attempt_at INTEGER,
    sent_at          INTEGER,
    skip_reason      TEXT,
    error            TEXT
);
CREATE UNIQUE INDEX notifications_live_uq
    ON notifications (event_id, kind, scheduled_at)
    WHERE status IN ('scheduled', 'sending', 'sent');
CREATE INDEX notifications_due_idx ON notifications (status, scheduled_at);

CREATE TABLE notification_parts (
    notification_id INTEGER NOT NULL REFERENCES notifications (id) ON DELETE CASCADE,
    part_no         INTEGER NOT NULL,
    recipients_json TEXT NOT NULL,
    nonce           TEXT NOT NULL,
    status          TEXT NOT NULL CHECK (status IN ('pending', 'sent', 'failed')),
    message_id      TEXT,
    sent_at         INTEGER,
    PRIMARY KEY (notification_id, part_no)
);

CREATE TABLE support_requests (
    id              INTEGER PRIMARY KEY,
    conversation_id INTEGER REFERENCES conversations (id) ON DELETE SET NULL,
    user_id         TEXT NOT NULL,
    body            TEXT NOT NULL,
    channel_id      TEXT,
    message_id      TEXT,
    status          TEXT NOT NULL,
    created_at      INTEGER NOT NULL
);

CREATE TABLE action_log (
    id          INTEGER PRIMARY KEY,
    at          INTEGER NOT NULL,
    actor_id    TEXT,
    action      TEXT NOT NULL,
    target_type TEXT,
    target_id   TEXT,
    result      TEXT NOT NULL CHECK (result IN ('ok', 'partial', 'failed', 'denied')),
    detail_json TEXT
);
CREATE INDEX action_log_at_idx ON action_log (at);

CREATE TABLE manual_documents (
    doc_id          TEXT PRIMARY KEY,
    path            TEXT NOT NULL,
    title           TEXT NOT NULL,
    visibility      TEXT NOT NULL CHECK (visibility IN ('public', 'roles', 'admins')),
    roles_json      TEXT NOT NULL DEFAULT '[]',
    activities_json TEXT NOT NULL DEFAULT '[]',
    discord_url     TEXT,
    updated         TEXT,
    sha256          TEXT NOT NULL,
    indexed_at      INTEGER NOT NULL,
    status          TEXT NOT NULL CHECK (status IN ('ok', 'invalid')),
    error           TEXT
);

CREATE TABLE manual_chunks (
    id           INTEGER PRIMARY KEY,
    doc_id       TEXT NOT NULL REFERENCES manual_documents (doc_id) ON DELETE CASCADE,
    position     INTEGER NOT NULL,
    heading_path TEXT NOT NULL,
    device_tag   TEXT,
    body         TEXT NOT NULL
);

CREATE VIRTUAL TABLE manual_chunks_fts USING fts5 (
    heading_path, body,
    content = 'manual_chunks', content_rowid = 'id',
    tokenize = 'trigram'
);

CREATE TABLE ai_usage (
    id                 INTEGER PRIMARY KEY,
    at                 INTEGER NOT NULL,
    user_id            TEXT,
    request_id         TEXT,
    purpose            TEXT,
    model              TEXT NOT NULL,
    input_tokens       INTEGER NOT NULL DEFAULT 0,
    output_tokens      INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens  INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd_est       REAL NOT NULL DEFAULT 0,
    stop_reason        TEXT,
    error              TEXT
);
CREATE INDEX ai_usage_at_idx ON ai_usage (at);
