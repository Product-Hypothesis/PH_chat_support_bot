-- 段階 2b：マニュアルの検索用の列と FTS5 表の作り直し（仕様 09 §14.10、CH-006）
-- 表示用の heading_path・body は原文のまま持ち、NFKC 正規化した写しを検索用の列に持つ。
-- 外部コンテンツ型の FTS5 の列は content の表の同じ名前の列から読まれるので、列の名前をそろえる。
-- 2b より前の版では索引を作っていないので、表は空のまま移る。

ALTER TABLE manual_chunks ADD COLUMN search_heading TEXT NOT NULL DEFAULT '';
ALTER TABLE manual_chunks ADD COLUMN search_body TEXT NOT NULL DEFAULT '';

CREATE UNIQUE INDEX manual_chunks_doc_position ON manual_chunks (doc_id, position);

DROP TABLE manual_chunks_fts;

CREATE VIRTUAL TABLE manual_chunks_fts USING fts5 (
    search_heading, search_body,
    content = 'manual_chunks', content_rowid = 'id',
    tokenize = 'trigram'
);
