-- 段階 2c：本人の今日の依頼の数を数えるための索引（仕様 09 §15.13、CH-007）
-- 表の追加・変更はない（相談・履歴・利用量の表は 0001 にある）。

CREATE INDEX ai_usage_user_at_idx ON ai_usage (user_id, at);
