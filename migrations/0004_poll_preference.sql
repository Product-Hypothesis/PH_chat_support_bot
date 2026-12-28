-- 日程の回答を 5 段階にする（09 §41.2、CH-081）。CHECK を広げるために slot_responses を作り直す。
-- 値は書き換えない。slot_responses を参照する表・索引・トリガは無い。
CREATE TABLE slot_responses_new (
    slot_id    INTEGER NOT NULL REFERENCES event_slots (id) ON DELETE CASCADE,
    user_id    TEXT NOT NULL,
    answer     TEXT NOT NULL CHECK (answer IN ('best', 'yes', 'avoid', 'maybe', 'no')),
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (slot_id, user_id)
);

INSERT INTO slot_responses_new (slot_id, user_id, answer, updated_at)
    SELECT slot_id, user_id, answer, updated_at FROM slot_responses;

DROP TABLE slot_responses;

ALTER TABLE slot_responses_new RENAME TO slot_responses;
