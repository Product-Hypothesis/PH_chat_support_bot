"""利用者に見える定型文（仕様 09 §13.3）。Bot の名前・口調は仮値（20 Q01）。決まったらここを差し替える。"""

from __future__ import annotations

from app.core.commands import ja_command

# 文の中の命令名は日本語の表示名で書き、字で書かない（09 §24.3、D-49、CH-020）
CMD_ASK = ja_command("ask")
CMD_EVENT_CREATE = ja_command("event", "create")
CMD_EVENT_LIST = ja_command("event", "list")  # CH-026（09 §31.7）
CMD_ANSWER = ja_command("answer")
CMD_ADMIN_REINDEX = ja_command("admin", "reindex")
CMD_ADMIN_RESUME = ja_command("admin", "resume")  # CH-028（09 §33.3）
CMD_ADMIN_STATUS = ja_command("admin", "status")  # CH-094（09 §47.4）
CMD_BOT = ja_command("bot")  # CH-017 の /bot（日本語の表示名「メニュー」。09 §24.3 の申し送り）

BOT_NAME = "サポートAI"  # D-85（D-72 の名前を変えた。CH-097）

PANEL_TEXT = f"**{BOT_NAME}** です。\n参加先を探したり、使い方を聞いたりできます。下のボタンから選んでください。"

BTN_FIND = "参加先を探す"
BTN_ASK = "使い方を聞く"
BTN_RECRUIT = "募集を作る"
BTN_SUPPORT = "運営に相談"
BTN_OTHER_ACTIVITIES = "ほかの活動を見る"
BTN_MENU = "案内に戻る"  # 本人のみの返事からメニューへ戻る（09 §13.10、CH-021）

LIST_PROMPT = "どの活動を探していますか？"
LIST_PLACEHOLDER = "活動を選んでください"
LIST_EMPTY = "案内できる活動がまだ登録されていません。"
ACTIVITY_GONE = "この活動は今は案内していません。"

CARD_CHANNELS = "チャンネル："
CARD_HIDDEN_CHANNELS = "参加するにはロール（役職）が必要なチャンネルがあります。［運営に相談］から聞いてください。"
CARD_EVENTS = "受付中の募集："
CARD_NO_EVENTS = "今、受付中の募集はありません。"
CARD_TRUNCATED = "（一部を省きました）"

SEARCH_MODAL_TITLE = "マニュアルを探す"
SEARCH_MODAL_LABEL = "探したいこと"
SEARCH_MODAL_PLACEHOLDER = "例：音声 聞こえない スマホ"
SEARCH_PICK = "マニュアルで見つかった説明です。読みたいものを押してください。"
TOPIC_DEVICE_ASK = "端末によって手順が違います。使っている方を押してください。"
TOPIC_STALE = "この候補は古くなりました。もう一度探してください。"
SEARCH_NOT_FOUND = "マニュアルに該当する説明が見つかりませんでした。"
SEARCH_NO_MANUALS = "マニュアルがまだ登録されていません。"
SEARCH_POSTED = "掲示：{url}"
BTN_SEARCH_AGAIN = "もう一度探す"

ADMIN_ONLY = "この操作は運営の方だけができます。"
REINDEX_DONE = "索引を作り直しました：文書 {documents} 件・節 {chunks} 件・除外 {excluded} 件"
REINDEX_DIR_FAILED = "マニュアルのフォルダを読めませんでした。索引は変えていません。"
REINDEX_FAILED = "索引の作り直しに失敗しました。"
REINDEX_PARTIAL = "一部の文書（{failed} 件）を書き換えられませんでした。次の走査で書き直します。"
ADMIN_MANUAL_INDEX_BROKEN = "マニュアルの索引が壊れている恐れがあります（検索で {reason}）。次の走査で作り直します。"
RECRUIT_DENIED = "募集は担当の方が作れます。"

WRONG_GUILD = "このサーバーでは使えません。"
INTERACTION_FAILED = "うまく処理できませんでした。少し時間をおいてもう一度押してください。"

# 2c：Claude との相談（09 §15）
BTN_KEYWORD = "キーワードで探す"
BTN_INPUT = "入力する"
BTN_REPLY = "返事を書く"  # 聞き返しへの返事（09 §44.3、CH-084）
BTN_SOLVED = "解決した"
BTN_MORE = "もっと詳しく"
BTN_RESET = "最初に戻る"
# 出典の節の全文（09 §48、CH-098）
BTN_FULL = "全文を見る"
BTN_FULL_N = "全文 {n}"  # 出典が複数のとき。n は出典の行の番号
FULL_STALE = (
    "この説明は今は開けません。マニュアルが変わった可能性があります。［キーワードで探す］から探してみてください。"
)
ASK_MODAL_TITLE = "使い方を聞く"
ASK_MODAL_LABEL = "聞きたいこと"
ASK_MODAL_PLACEHOLDER = "例：スマホで音声が聞こえません"
INPUT_MODAL_TITLE = "続けて聞く"
INPUT_MODAL_LABEL = "聞きたいこと"
REPLY_MODAL_TITLE = "質問に答える"
REPLY_MODAL_LABEL = "あなたの返事"
REPLY_STALE = "この質問は古くなりました。最新の返事のボタンから答えてください。"
# 募集先の行（09 §44.2）。末尾の改行は、本文との間の空行
RECRUIT_TARGET = "募集先：**{activity}**\n違うときは、活動の名前を書いてください。\n"
RECRUIT_TARGET_LINK = "募集先：**{activity}**（投稿先 <#{forum}>）\n違うときは、活動の名前を書いてください。\n"
MORE_UTTERANCE = "もっと詳しく教えてください。"
AI_RESTARTED = "長くなったので、新しい相談として続けます。"
AI_PUBLIC_FOLLOW = "続きは［入力する］か、@Bot を付けて書いてください。"
AI_PUBLIC_REPLY = "続きは［返事を書く］か、@Bot を付けて書いてください。"
AI_DOWN = "AI の応答が今使えません（一時的な障害）。ボタンからの案内と、キーワードでのマニュアル検索は使えます。"
AI_BUSY = "少し時間をおいてからもう一度お試しください。"
AI_MONTHLY_LIMIT = "今月の AI 相談の上限に達しました。キーワードでのマニュアル検索は使えます。"
AI_DAILY_LIMIT = "今日の AI 相談の上限に達しました。キーワードでのマニュアル検索は使えます。"
AI_COOLDOWN = "少し待ってからもう一度お試しください。"
AI_REFUSAL = "この内容にはお答えできません。"
AI_FAILED = "うまく答えをまとめられませんでした。言い方を変えるか、［キーワードで探す］を使ってください。"
AI_INTERNAL = "うまく処理できませんでした。少し時間をおいてもう一度お試しください。"
AI_PROCESSING = "前の依頼を処理中です。少しお待ちください。"
AI_EMPTY = "聞きたいことを書いてください。"
AI_UNAVAILABLE = "AI の相談は今使えません。キーワードでマニュアルを探せます。"
CONV_ENDED = "前の相談は終了しました。［使い方を聞く］から新しく相談してください。"
CONV_NOT_YOURS = "これは <@{owner}> さんの相談です。あなたの相談は［使い方を聞く］から始められます。"
CONV_STALE = "この選択肢は古くなりました。最新の返答のボタンを使ってください。"
CONV_SOLVED = "よかったです。またいつでも聞いてください。"
# 2d：操作支援（09 §16）
BTN_DONE = "できた"
BTN_STUCK = "まだ分からない"
BTN_NEXT = "次の手順へ"
BTN_SMARTPHONE = "スマホ"
BTN_PC = "PC"
BTN_IPHONE = "iPhone"
BTN_ANDROID = "Android"
STEP_HEAD = "**手順 {n}**"
STEP_LAST = "これで解決しなければ、［運営に相談］から運営に聞いてください。"
STEP_NOT_FOUND = "マニュアルに手順が見つかりませんでした。"
STEP_LIMIT = "手順が多くなりました。ここから先は、［運営に相談］から運営に聞くのがおすすめです。"
DEVICE_ASK = "使っている端末を選んでください。"
# 一般的な案内とチャンネルのリンク（09 §43、CH-083）
GENERAL_HEAD = (
    "**一般的な案内**：マニュアルに無い、Discord の一般的な使い方です。"
    "画面の名前が違うことや、このサーバーの決まりが別にあることがあります。"
)
CHANNEL_LINKS = "開く：{links}"
STEP_DONE_ASK = "できたんですね。それで困りごとは解決しましたか？"
STUCK_UTTERANCE = "示された手順ではうまくいきませんでした。別の方法か、その前に確かめることを教えてください。"
NEXT_UTTERANCE = "その手順はできましたが、まだ解決していません。次の手順を教えてください。"
DEVICE_UTTERANCE = "使っている端末は{name}です。"
STEP_FALLBACK = "直前の手順の根拠にしたマニュアルの節です："
MENTION_EMPTY = "聞きたいことを @Bot に続けて書いてください。案内チャンネル（<#{guide}>）のボタンからも始められます。"
MENTION_UNAVAILABLE = (
    "AI の相談は今使えません。案内チャンネル（<#{guide}>）の［使い方を聞く］から、キーワードでマニュアルを探せます。"
)
MENTION_FALLBACK_PREFIX = "<@{user}> さんへ："
ADMIN_AI_NO_KEY = "ANTHROPIC_API_KEY が無いので AI の相談を止めています。"
ADMIN_AI_CIRCUIT = "AI の呼び出しが続けて失敗したので 5 分止めます（最後の失敗：{reason}）。"
ADMIN_AI_AUTH = "Claude API の鍵か権限に問題があります（{reason}）。"
ADMIN_AI_BAD_REQUEST = "Claude API が要求を受け付けませんでした（{reason}）。"
USAGE_TEXT = (
    "今月の Claude の利用量（{tz} の月初から）\n"
    "・依頼：{requests} 件（今日 {today} 件）\n"
    "・API の呼び出し：{calls} 回（失敗 {failed} 回）\n"
    "・トークン：入力 {input:,}／出力 {output:,}／キャッシュ読み {cache_read:,}／キャッシュ書き {cache_write:,}\n"
    "・概算費用：${cost:.2f}（月の上限 ${budget:.2f}）"
)
USAGE_CIRCUIT = "・AI の呼び出しを止めています（<t:{until}:t> まで）"
USAGE_STOPPED = "・AI の相談は今止まっています（無効・鍵なし・マニュアルを送らない設定のいずれか）"
USAGE_NOTE = "概算です。正確な額は Anthropic のコンソールで確かめてください。"

MENTION_OUTSIDE = "ここでは受け付けていません。案内チャンネル（<#{guide}>）から話しかけてください。"
# Bot のロールへのメンションで本文が届かなかったとき（09 §24.4、CH-020）
MENTION_ROLE_UNREAD = (
    "この呼び方では、Bot がメッセージを読めませんでした。"
    "入力欄で「@」を打ったら、一覧の上の方の「メンバー」の見出しの下にある Bot の名前を選んで送ってください。"
    "案内チャンネル（<#{guide}>）のボタンからも始められます。"
)
DM_GUIDE = "サーバーの案内チャンネルから話しかけてください：{url}"

# 後で .format(guide=...) を掛けるので、f-string の行に {guide} を置かない（09 §24.3）
HELP_TEXT = (
    f"`{CMD_BOT}` でいつでもこのメニューを出せます\n"
    f"**{BOT_NAME}** でできること\n"
    "・参加先を探す：活動ごとのチャンネルと受付中の募集を案内します\n"
    "・使い方を聞く：マニュアルをもとに AI が答えます（使えないときはキーワードで探せます）。"
    f"`{CMD_ASK}` でも聞けます\n"
    "・募集を作る：募集担当の方は［募集を作る］から、候補の日時を書いて募集を作れます"
    f"（候補を空にすると AI と相談して作れます）。`{CMD_EVENT_CREATE}` でも開けます\n"
    "・運営に相談：困っていることを運営に送れます\n"
    f"・予定を見る：`{CMD_EVENT_LIST}` で受付中の募集を見られます\n"
    f"・日程に答える：募集のスレッドの中で `{CMD_ANSWER}` から日程に回答できます\n"
    "案内チャンネル（<#{guide}>）のボタンから始めてください。"
)

# CH-017：/bot のメニュー（09 §26.3・§26.10）
MENU_HEAD = f"### {BOT_NAME} のメニュー"
MENU_LEAD = "やりたいことを押してください。入力が要るものは、その場で入力画面が開きます。"
MENU_ANSWER = "**{title}** の日程に答える"

ADMIN_PANEL_OLD_LEFT = (
    "案内パネルを新しいチャンネルに置きました。"
    "古いパネルが残っています（チャンネル {channel}、メッセージ {message}）。不要なら消してください。"
)
ADMIN_PANEL_FETCH_FAILED = "案内パネルを確かめられませんでした（{reason}）。二重に置かないよう、今回は何もしません。"
ADMIN_PANEL_NOT_BOT = "案内パネルとして記録したメッセージ（{message}）が Bot の投稿ではありません。今回は何もしません。"
ADMIN_PANEL_EDIT_FAILED = "案内パネルを更新できませんでした（{reason}）。"
ADMIN_PANEL_POST_FAILED = "案内パネルを置けませんでした（{reason}）。"
ADMIN_PANEL_SAVE_FAILED = "案内パネルを置きましたが、記録を保存できませんでした（{reason}）。"
ADMIN_PANEL_HISTORY_FAILED = (
    "案内チャンネルの履歴を読めませんでした（{reason}）。二重に置かないよう、今回は案内パネルを置きません。"
)
ADMIN_COMMANDS_SYNC_FAILED = "スラッシュコマンドを登録できませんでした（{reason}）。次の起動で再試行します。"

# 3a：入力フォームによる募集の作成（09 §17）
RECRUIT_NO_ACTIVITY = "募集できる活動が設定されていません。"
BTN_FORM = "入力画面で作る"  # 09 §26.10（CH-015〜016 は「日時を選んで作る」）
RECRUIT_CHOOSE_ACTIVITY = "どの活動の募集を作りますか？"
RECRUIT_ACTIVITY_PLACEHOLDER = "活動を選んでください"  # 09 §26.4 でも使う（CH-034）
RECRUIT_DENIED_ACTIVITY = "この操作は {activity} の募集担当の方だけができます。"
RECRUIT_MEMBER_UNAVAILABLE = "権限を確かめられませんでした。少し時間をおいてもう一度お試しください。"
RECRUIT_ACTIVITY_GONE = "この活動は今は募集できません。"

FORM_TITLE = "募集を作る（{activity}）"
FORM_TITLE_MAX = 45  # モーダルの題名の上限
FORM_TITLE_LABEL = "題名"
FORM_NOTES_LABEL = "補足"

FORM_ERRORS_HEAD = "入力に誤りがあります。"
ERR_TITLE_EMPTY = "題名を入力してください"
ERR_TITLE_NEWLINE = "題名は 1 行にしてください"
ERR_LINE = "{n} 行目：{line}：{msg}"
ERR_LINES_MORE = "ほか {n} 行に誤りがあります。"  # 行の誤りの上限を超えた分（09 §17.4・§37.4。CH-045）
ERR_SLOT_FORMAT = "日時は 11/20 21:00 のように書いてください"  # CH-017（09 §26.5・§26.10）
ERR_SLOT_NO_TIME = "時刻がありません"
ERR_SLOT_PAST = "過去の日時です"
ERR_SLOT_NONEXISTENT = "その時刻はありません"
ERR_SLOTS_EMPTY = "候補日時を入力してください"
ERR_SLOTS_TOO_MANY = "候補は {max} 件までです"
ERR_DEADLINE_REQUIRED = "候補が 2 つ以上のときは締切を入れてください"
ERR_DEADLINE_FORMAT = "締切を読み取れませんでした"
ERR_DEADLINE_PAST = "締切が過去です"
ERR_ATTENDANCE_DEADLINE = "出欠の締切は開催日時までにしてください"
ERR_FORUM_MISSING = "投稿先のフォーラムが見つかりません。運営に知らせました"
ERR_FORUM_TAGS = "投稿先のフォーラムのタグの設定が足りません。運営に知らせました"
ERR_NOTES_TOO_LONG = "補足が長すぎます。短くしてください"
ERR_TEMPLATE_TOO_LONG = "募集の本文の型が長すぎます。運営に知らせました"
ERR_NO_TARGETS = "対象者がいません。ロールか個人を指定してください"
ERR_TARGETS_UNAVAILABLE = "対象者を取得できませんでした"
WARN_DEADLINE_AFTER_FIRST = "締切が最初の候補日時より後です"
WARN_FAR_FUTURE = "半年以上先の候補があります。年を確かめてください"  # CH-017（09 §26.5）

# CH-017：確認カード（09 §26.7）
CARD_CONFIRM_HEAD = "### 募集の確認"
CARD_CONFIRM_PREVIEW = "**本文の冒頭**"
CARD_DONE_HEAD = "### 募集を作成しました"
CARD_DONE_TITLE = "**題名**　{title}"
CONFIRM_HEAD = "この内容で作成します。確かめてから［この内容で作成］を押してください。"
CONFIRM_KIND_POLL = "日程調整（候補 {n} 件）"
CONFIRM_KIND_ATTENDANCE = "出欠のみ"
CONFIRM_FILLED = "（時刻は既定の {time} を補いました）"
CONFIRM_HIDDEN = "うち {n} 人は投稿先を見られません"
CONFIRM_EXPIRES = "この画面は <t:{ts}:t> まで有効です。"
BTN_EXEC = "この内容で作成"
BTN_EDIT = "修正する"
BTN_CANCEL = "やめる"
ROLES_PLACEHOLDER = "対象のロールを選んでください"

PROPOSAL_STALE = "この確認画面は古くなっています。もう一度［募集を作る］からお試しください。"
PROPOSAL_NOT_YOURS = "これは <@{user}> さんの確認画面です。"
PROPOSAL_DONE = "この募集はもう作成しました。"
PROPOSAL_EXECUTING = "作成中です。少しお待ちください。"
PROPOSAL_CANCELLED = "この確認画面は取り消しました。"
PROPOSAL_UNUSABLE = "この確認画面は使えなくなりました。もう一度［募集を作る］からお試しください。"
PROPOSAL_CANCEL_DONE = "やめました。"
ROLES_OUT_OF_RANGE = "選べないロールが含まれています。"

EXEC_TIME_PASSED = "日時が過ぎたので作成できませんでした。もう一度作ってください。"
EXEC_DB_FAILED = "作成に失敗しました。"
EXEC_FORBIDDEN = (
    "Bot がフォーラムに投稿できませんでした（権限か、"
    "モデレーター専用のタグの設定を確かめてください）"
    "。運営に知らせました。"
)
EXEC_POST_FAILED = "投稿を作れませんでした。運営に知らせました。"
EXEC_UNKNOWN = "作成の結果を確かめられませんでした。運営に知らせました。"
EXEC_UNEXPECTED = "途中で問題が起きました。運営に知らせました。"
EXEC_DONE = "募集を作成しました：{link}"
EXEC_TARGETS = "対象者：{n} 人"
EXEC_NO_PANEL = "パネルを置けませんでした。運営に知らせました。"
EXEC_INTERRUPTED = "中断"

PANEL_POLL_HEAD = "**日程の回答**"
PANEL_ATTENDANCE_HEAD = "**出欠**"
PANEL_SLOT_LINE = "{n}. {when}　◎ {best}／○ {yes}／△ {avoid}／未定 {maybe}／× {no}"
PANEL_ANSWERED = "回答済み {done}／対象 {n} 人"
PANEL_NON_TARGET = "（対象外の回答 {n} 人。数には含めていません）"
PANEL_OPEN = f"受付中です。［回答する］か、このスレッドで `{CMD_ANSWER}` から回答してください。"
PANEL_CLOSED = "締切を過ぎました。開催日の確定をお待ちください。"
PANEL_DEADLINE = "締切：{when}"
PANEL_NO_DEADLINE = "締切：なし"
BTN_ANSWER = "回答する"
BTN_ANSWER_PART = ("回答する（1〜5）", "回答する（6〜10）")  # 候補 6 件以上のパネル（09 §20.6）
BTN_STATUS = "回答状況"
BTN_CONFIRM_DATE = "開催日を確定する"
BTN_MANAGE = "管理"
BTN_ATTEND = "参加"
BTN_ABSENT = "不参加"
BTN_UNDECIDED = "未定"
EVENT_PANEL_STALE = "この案内は古くなっています。"
EVENT_PANEL_PREPARING = "この操作は準備中です。"

# CH-017：予定のパネルのカード（正本は 09 §26.9・§26.10。上の文は V1 のまま残すパネル render_v1 が使う）
PANEL_POLL_OPEN_HEAD = "### 日程調整　受付中"
PANEL_POLL_CLOSED_HEAD = "### 日程調整　締切済み"
PANEL_CARD_DEADLINE = "締切　{when}（<t:{ts}:R>）"
PANEL_CARD_NO_DEADLINE = "締切　なし"
PANEL_ANSWERED_CARD = "回答　{done} / {n} 人"
PANEL_CARD_NON_TARGET = "　（対象外の回答 {n} 人）"
PANEL_CARD_SLOT = "**{n}.** {when}"
PANEL_STAR = "　⭐"
# 日程の回答の数（09 §41.1 の順。answers.VALUES の値ごとの数を差し込む）
SLOT_COUNTS = "◎ {best}・○ {yes}・△ {avoid}・未定 {maybe}・× {no}"
PANEL_SLOT_COUNTS = SLOT_COUNTS + "・未回答 {none}"
# アイコンつきの日程回答パネル（09 §40.1）
PANEL_POLL_NAMES = "{label}：{names}"  # ◎・○・△ の区分ごと（09 §41.4）
PANEL_POLL_ICONS = "候補 {n} の回答のアイコン"
PANEL_V1_KEPT = "予定 {event} のパネルを新しい見た目にできなかったので、今の見た目のまま更新します。"

# 日程の回答のモーダル・送信・/answer（正本は 09 §20.3〜§20.5。§19.3 の判定の文はそのまま）
ANSWER_MODAL_TITLE = "日程の回答：{title}"
ANSWER_PART_SUFFIX = ("（1〜5）", "（6〜10）")
ANSWER_SLOT_LABEL = "{n}. {when}"
ANSWER_PLACEHOLDER = "未回答"
ANSWER_UNANSWERED = "未回答"
ANSWER_LEFT = "未回答：{n} 件"
ANSWER_ALL_DONE = "すべての候補に回答済みです"
ANSWER_YOU_NON_TARGET = "あなたはこの募集の対象ではありません。回答は「対象外」として集計されます。"
ANSWER_LABELS = {
    "best": "◎ ぜひ",
    "yes": "○ 参加可能",
    "avoid": "△ できれば避けたい",
    "maybe": "未定",
    "no": "× 不可",
}
# 入力画面の選択肢の説明（無い値は説明なし。09 §41.1）
ANSWER_DESCRIPTIONS = {"best": "この日がよい", "avoid": "参加はできるが、別の日がよい"}
ANSWER_OPTION = "{n}. {when} ― {label}"
ANSWER_SAVED = "回答を保存しました（変更 {n} 件）。"
ANSWER_REFLECT = "パネルの集計には 30 秒ほどで反映されます。"
ANSWER_NO_CHANGE = "変更はありません。"
ANSWER_CMD_OUTSIDE = f"日程の回答は、募集のスレッドの中で `{CMD_ANSWER}` を使ってください。"
ANSWER_CMD_NO_POLL = "この募集に日程の回答はありません。"
ANSWER_CMD_WHICH = "どちらの候補に回答しますか？"
BTN_PART = ("1〜5 件目", "6〜10 件目")
ANSWER_STALE = (
    f"この回答画面は古くなっています。パネルの［回答する］か、スレッドの `{CMD_ANSWER}` から開き直してください。"
)
ANSWER_CONFIRMED = "開催日が決まったので、日程の回答は締め切りました。"
ANSWER_NOT_OPEN = "この募集の回答は受け付けていません。"
ANSWER_LATE = "締切（{when}）を過ぎたので、回答は受け付けていません。"
ANSWER_NOT_TARGET = "この募集の対象ではないため、回答できません。"

# 回答状況（09 §19.5）
STATUS_HEAD = "**{title}** の回答状況（<t:{now}:f> 時点）"
STATUS_SLOT = "{n}. {when}"
STATUS_SHORT = {"best": "◎", "yes": "○", "avoid": "△", "maybe": "未定", "no": "×"}
STATUS_ANSWER_NAMES = "　{label} {count}：{names}"
STATUS_ANSWER_NONE = "　{label} 0"
STATUS_PARTIAL = "回答の途中（{n} 人）：{names}"
STATUS_NOT_YET = "未回答（{n} 人）：{names}"
STATUS_OTHERS = "対象外の人の回答（{n} 人）：{names}"
STATUS_PARTIAL_COUNT = "回答の途中 {n} 人"
STATUS_NOT_YET_COUNT = "未回答 {n} 人"
STATUS_OTHERS_COUNT = "対象外の回答 {n} 人"
STATUS_MORE = "、ほか {n} 人"
STATUS_NOBODY = "なし"
UNKNOWN_PERSON = "（不明な人）"
NAME_SEP = "、"
STATUS_OTHER_ITEM = "{name}（{detail}）"
STATUS_OTHER_PART = "{n}. {label}"
STATUS_OTHER_SEP = "・"
# CH-017：回答状況のカード（09 §26.9）。名前の出し方と段階は上の文と同じ
STATUS_CARD_HEAD = "### {title} の回答状況\n<t:{now}:f> 時点"
STATUS_CARD_SLOT = "**{n}.** {when}"
STATUS_CARD_NAMES = "{label} {count}：{names}"
STATUS_CARD_NONE = "{label} 0"
STATUS_CARD_COUNTS = SLOT_COUNTS

# 予定のパネルの更新（09 §19.6）
ADMIN_EVENT_PANEL_FAILED = "予定 {event}（{title}）のパネルを更新できませんでした：{reason}。{link}"
# 終わった予定のパネル（09 §47.3）。1 回の走査の分を 1 通にまとめる
ADMIN_ENDED_PANELS_FAILED = (
    "終わった予定のパネルを更新できず、前の表示が残っています（やり直しません）。"
    "記録を消した人（`/運営 記録の消去`）がいれば、"
    "名前やアイコンが残っていないか開いて確かめ、手で消してください："
)
ADMIN_ENDED_PANEL_LINE = "- 予定 {event}「{title}」{reason}：{link}"
PANEL_FAIL_GONE = "パネルが消えています"
PANEL_FAIL_THREAD = "スレッドが見つかりません"
PANEL_FAIL_FORBIDDEN = "権限がありません"
PANEL_FAIL_LOCKED = "スレッドがロックされているため、パネルを更新できません"
PANEL_FAIL_ARCHIVED = "スレッドのアーカイブを解除できません"
PANEL_FAIL_HTTP = "Discord が更新を断りました（{status}）"

STARTER_MARKER = "作成番号：{id}"
SLOTS_IN_PANEL = "候補日時はパネルを見てください"
NO_DEADLINE = "なし"
UNKNOWN_ROLE = "（不明なロール）"
DEFAULT_TEMPLATE = (
    "**{title}**\n"
    "活動：{activity}\n"
    "作成：{organizer}\n\n"
    "日時：\n{slots}\n\n"
    "締切：{deadline}\n"
    "対象：{targets}\n\n"
    "{notes}"
)

ADMIN_FORUM_MISSING = "活動 {activity} の投稿先フォーラム（{forum}）が見つからないか、フォーラムではありません。"
ADMIN_FORUM_TAGS = (
    "活動 {activity} の投稿先フォーラムのタグの設定が足りません（タグ必須：{required}、"
    "設定：{tags}、フォーラムに無いタグ：{missing}）"
    "。"
)
ADMIN_TEMPLATE_TOO_LONG = "活動 {activity} のテンプレート（{template}）が長く、募集の本文が 2000 字に収まりません。"
ADMIN_POST_FAILED = "募集の投稿を作れませんでした（活動 {activity}、予定 {event}）：{reason}"
ADMIN_UNKNOWN = (
    "募集の投稿の結果を確かめられませんでした（予定 {event}、"
    "提案 {proposal}）。本人が確認画面の［この内容で作成］をもう一度押すか、"
    "Bot を再起動すると続きを行います。"
)
ADMIN_UNEXPECTED = (
    "募集の作成の途中で問題が起きました（提案 {proposal}）"
    "：{reason}。［この内容で作成］をもう一度押すか再起動で続きを行います。"
)
ADMIN_NO_PANEL = "募集のパネルを置けませんでした（予定 {event}：{link}）：{reason}"
ADMIN_STATUS_RACE = "募集の状態を進められませんでした（予定 {event}）。"
ADMIN_DUPLICATE_THREADS = (
    "同じ作成番号の募集が複数あります（予定 {event}）：{links}。古いものを使います。ほかは手で消してください。"
)
ADMIN_RESUMED = "募集の作成を続けました：{link}（作成者 <@{user}>）"
ADMIN_RESUME_FAILED = "募集の作成を続けられませんでした（提案 {proposal}、作成者 <@{user}>）：{reason}"
ADMIN_RESUME_PENDING = (
    "募集の作成の続きを確かめられませんでした（提案 {proposal}）：{reason}。次の押下か再起動で続けます。"
)

# 3b：会話による募集の作成（09 §18）
BTN_CHAT = "会話で作る"
BTN_OPEN_CONFIRM = "確認画面を開く"
RECRUIT_CHAT_UNAVAILABLE = "AI の相談は今使えません。［入力画面で作る］から作れます。"
RECRUIT_CHAT_MODAL_TITLE = "募集を作る（会話）"
RECRUIT_CHAT_MODAL_LABEL = "作りたい募集"
RECRUIT_CHAT_MODAL_PLACEHOLDER = "例：12月の土曜の夜に定例会の日程調整をしたい"
RECRUIT_CHAT_UTTERANCE = "募集を作りたいです。\n{text}"

# CH-016 の入口のモーダルから残すもの（09 §22.5。CH-017 で入口は §26.4 のモーダルに置き換え）
RECRUIT_ENTRY_STALE = "この入力画面は古くなっています。もう一度［募集を作る］からお試しください。"
RECRUIT_CHAT_UTTERANCE_ACT = "募集を作りたいです。\n活動：{activity}\n{text}"
PROPOSE_FIXABLE_HEAD = "募集の内容に誤りがあります。利用者に聞き直してください："
PROPOSE_ADMIN_HEAD = "今は募集を作れません（運営に知らせました）。聞き直さず、そのことを利用者に伝えてください："
PROPOSE_DENIED_PUBLIC = "この場所では募集を作れません。案内チャンネルの［募集を作る］から作れます。"
PROPOSE_OK_HEAD = (
    "確認画面を利用者に出します（まだ作成されていません）。利用者が確認画面の［この内容で作成］を押すと作成されます。"
)
# 提案があるのに Claude の本文が空のとき（09 §15.8、CH-091）
PROPOSE_EMPTY_TEXT = (
    "募集の内容をまとめました。まだ作成されていません。"
    "［確認画面を開く］で内容を確かめて、［この内容で作成］を押すと作成されます。"
)
PROPOSE_ERR_TITLE_LONG = "題名は 100 字までにしてください"
PROPOSE_ERR_NOTES_LONG = "補足は 500 字までにしてください"
PROPOSE_ERR_DEADLINE_LONG = "締切は 1 つの日時で書いてください"
PROPOSE_ERR_SLOTS_COUNT = "候補日時は 1〜{max} 件で指定してください"
PROPOSE_ERR_SLOT_ITEM = "{n} 件目：日時は 1 件ずつ、40 字までで分けてください"
PROPOSE_ERR_SHAPE = "入力の形が正しくありません"

# 締切の選択肢（正本は 09 §21.5、CH-015。CH-017 の募集のモーダル §26.4 でも使う）
BUILDER_DEADLINE_NAMES = {
    "day_before": "最初の候補の前日",
    "two_days": "最初の候補の 2 日前",
    "week": "最初の候補の 1 週間前",
    "tomorrow": "明日",
    "none": "なし（候補が 1 件のときだけ使えます）",
    "keep": "元の締切",
}
BUILDER_DEADLINE_OPTION = "締切：{name}"
BUILDER_RETIRED = "この画面は古くなりました。もう一度［募集を作る］からお試しください。"  # 09 §26.8

# CH-017：募集のモーダル（正本は 09 §26.4・§26.6・§26.10）
RF_TITLE = "募集を作る"  # CH-033 から断りのモーダルの題名だけ（09 §36.6）
RF_FORM_TITLE = "募集を作る（送信の後、下に次の画面が出ます）"  # 募集のモーダルの題名（09 §36.6）
RF_ACT_LABEL = "活動"
RF_SLOTS_LABEL = "候補（1 行に 1 つ：日付と開始時刻）"
RF_SLOTS_PLACEHOLDER = "例）11/20 21:00\n11/22 20時\n11/22 22時半"
RF_SLOTS_DESC_AI = "空にすると、補足の内容で AI と相談して作ります"
RF_SLOTS_DESC = "年は省けます。同じ日に違う時刻も書けます"
RF_DEADLINE_LABEL = "締切"
RF_TITLE_LABEL = "題名"
RF_TITLE_DESC = "空なら活動名になります"
RF_NOTES_LABEL = "補足"
RF_NOTES_DESC_AI = "候補を空にしたときは、作りたい募集の内容を書いてください（AI に渡します）"
RF_NEED_SLOTS = "候補を 1 つ以上書いてください。"
RF_NEED_SLOTS_OR_NOTES = "候補か、補足（AI に相談する内容）のどちらかを書いてください。"
RF_FORM_GONE = "この画面は使えなくなりました。もう一度［募集を作る］からお試しください。"
RF_ENTRY_RENEWED = "入力画面が新しくなりました。もう一度［募集を作る］からお試しください。"
RF_EDIT_GONE = "元の確認画面は使えなくなったので、新しい募集として作り直せます。"
RF_CHAT_TITLE = "題名：{title}"
BTN_FIX = "直す"

# 運営への引き継ぎ（09 §27、CH-019）
HO_MODAL_TITLE = "運営に相談"
HO_TEXT_LABEL = "困っていること"
HO_TEXT_DESC = "送信の後、いちばん下に、運営に送る内容を確かめる画面が出ます。"  # 09 §36.6（CH-033）
# AI の相談から送るときは、要約のため Claude に送ることを入力の前に知らせる（09 §50.4、CH-106。100 字以内）
HO_TEXT_DESC_AI = (
    "送信すると相談の内容を AI（Claude）が要約します。その後、いちばん下の画面で確かめてから運営に送ります。"
)
HO_TEXT_PLACEHOLDER = "例：ボイスチャンネルに入っても相手の声が聞こえない"
HO_UNAVAILABLE = "今は運営に送れません。\n{contact}"
HO_INTERVAL = (
    "さきほど運営に送りました（受付番号 #{n}）。続けて伝えたいことは <t:{at}:R> から送れます。急ぐときは{contact}"
)
HO_STALE = "入力画面が古くなりました。もう一度［運営に相談］から送ってください。"
HO_EMPTY = "困っていることを書いてください。"
HO_GONE = "この確認画面は使えません。もう一度［運営に相談］から送ってください。"
HO_NOT_YOURS = "これは <@{user}> さんの確認画面です。"
HO_DONE = "運営に送りました（受付番号 #{n}）。"
HO_SENDING = "送っているところです。少し待ってください。"
HO_CANCELLED = "この確認画面は取り消しました。"
HO_EXPIRED = "この確認画面は期限が切れました。もう一度［運営に相談］から送ってください。"
HO_STOPPED = "やめました。"
HO_FAILED = "送れませんでした（理由：{reason}）。運営に直接声をかけてください。\n{contact}"
HO_UNSURE = "送れたか確かめられませんでした。運営に直接声をかけてください。\n{contact}"
HO_CONFIRM_HEAD = (
    "### 運営に送る内容の確認\nこの内容を運営のチャンネルに送ります。確かめてから［この内容で送る］を押してください。"
)
HO_EXPIRES = "<t:{at}:R> まで有効です"
HO_SENT_HEAD = "### 運営に送りました"
HO_SENT_BODY = "受付番号 #{n}\n運営から返事があるまで少し待ってください。急ぐときは{contact}"
HO_BTN_SEND = "この内容で送る"
HO_LABEL_TEXT = "**困っていること**"
HO_LABEL_DEVICE = "**端末**　{name}"
HO_LABEL_STEPS_CARD = "**試した手順**"
HO_LABEL_STEPS_POST = "**試した手順**（Bot が示した手順）"
HO_LABEL_PLACE = "**相談した場所**　<#{place}>"
# 段階 5c の要約（09 §34.7、CH-029）
HO_LABEL_SUMMARY_CARD = "**要約**（Bot が作成。違うところは［修正する］で直せます）"
HO_LABEL_SUMMARY_POST = "**要約**（Bot が作成。本人は送る前にこの内容を見ています）"
HO_LABEL_SUMMARY_POST_EDITED = "**要約**（Bot が作成し、本人が直したもの）"
HO_SUMMARY_FAILED = "（要約は付けられませんでした。困っていることと記録だけを送ります）"
HO_SUMMARY_LABEL = "要約"
HO_SUMMARY_DESC = "Bot が作った要約です。直せます。空にすると要約なしで送ります。"
HO_POST_HEAD = "**運営への相談**　受付番号 #{n}"
HO_POST_FROM = "<@{user}> さんから（相談した場所：<#{place}>）"
HO_POST_CONV = "（相談 ID {id}）"
HO_REASON_NO_CHANNEL = "引き継ぎ先チャンネルが見つかりません"
HO_REASON_FORBIDDEN = "Bot の権限が足りません"
HO_REASON_HTTP = "Discord がエラーを返しました（{status}）"
HO_REASON_UNSURE = "Discord の応答がありませんでした"
HO_ADMIN_FAILED = (
    "運営への相談 #{n} を引き継ぎ先に送れませんでした（{reason}）。"
    "引き継ぎ先チャンネルの設定と Bot の権限を確かめてください。"
)
HO_ADMIN_UNSURE = "運営への相談 #{n} を送れたか確かめられませんでした（{reason}）。#{n} は届いているかもしれません。"
HO_ADMIN_RESUME = (
    "運営への相談 #{n} を送れたか確かめられませんでした（<@{user}> さん）。届いていなければ本人に声をかけてください。"
)
HO_ADMIN_NO_REQUEST = (
    "運営への相談の下書き（番号 {draft}）に受付番号が無く、送れたか確かめられませんでした（<@{user}> さん）。"
    "届いていなければ本人に声をかけてください。"
)
# 届け先の確かめ（09 §50.2・§50.3、CH-106）
HO_BLOCKED = (
    "今は運営に送れません（届け先のチャンネルが、運営向けの設定になっていません）。"
    "運営に直接声をかけてください。\n{contact}"
)
HO_ADMIN_BLOCKED = (
    "引き継ぎ先チャンネルを誰でも見られるか、権限を確かめられないので、［運営に相談］を止めました。"
    "チャンネルの権限を確かめてください"
)
HO_ADMIN_PUBLIC = (
    "引き継ぎ先チャンネルは誰でも見られます。運営だけが見られるチャンネルにしてください。"
    "直すまで、［運営に相談］は送れません"
)
HO_ADMIN_VIEW_UNKNOWN = "引き継ぎ先チャンネルを見られる人を確かめられません。直るまで、［運営に相談］は送れません"
HO_ADMIN_OUTSIDERS = "引き継ぎ先チャンネルを、運営でない人が {n} 人見られます。見せてよい人か確かめてください"
ADMIN_LOG_PUBLIC = "運営ログのチャンネルは誰でも見られます。運営だけが見られるチャンネルにしてください"
ADMIN_LOG_OUTSIDERS = "運営ログのチャンネルを、運営でない人が {n} 人見られます。見せてよい人か確かめてください"
ADMIN_MEMBERS_INCOMPLETE = "メンバーを取得しきれていないので、運営でない人が見られるかを確かめきれていません"

# CH-023：段階 4b（開催日の確定と出欠。正本は 09 §28）
CONFIRM_DENIED = "開催日を確定できるのは、この募集を作った人（今もその活動の募集担当である人）と運営だけです。"
CONFIRM_ALREADY = "開催日はもう決まっています（{when}）。"
CONFIRM_EXPIRED = "最後の候補日時を過ぎたので、この募集は締め切られました。"
CONFIRM_NOT_POSSIBLE = "この募集は確定できません。"
CONFIRM_NO_SLOT = "確定できる候補がありません（どの候補も開始の時刻を過ぎています）。"
CONFIRM_STALE = "この入力画面は古くなっています。もう一度［開催日を確定する］からお試しください。"
CONFIRM_SLOT_PASSED = "選んだ候補は開始の時刻を過ぎました。もう一度［開催日を確定する］から選んでください。"
CONFIRM_BAD_DEADLINE = "出欠の締切（{when}）は過ぎているか、開催の開始より後です。ほかの締切を選んでください。"
CONFIRM_BAD_DEADLINE_UNKNOWN = "選んだ締切"
CONFIRM_RACE = "他の操作と重なりました。もう一度［開催日を確定する］からお試しください。"
CONFIRM_MEMBER_UNAVAILABLE = "今は権限を確かめられません。少し待ってからもう一度お試しください。"
CONFIRM_MODAL_TITLE = "開催日の確定"
CONFIRM_SLOT_LABEL = "開催日にする候補"
CONFIRM_SLOT_PLACEHOLDER = "候補を選んでください"  # 09 §28.3（CH-034）
CONFIRM_DEADLINE_LABEL = "出欠の締切"
CONFIRM_SLOT_OPTION = "{n}. {when}"
CONFIRM_CARRY_LABEL = "日程の回答を出欠に引き継ぐ"  # 09 §42.2
CONFIRM_CARRY_NAMES = {  # 値 → (表示, 説明)
    "yes": ("引き継ぐ", "◎・○ は参加、× は不参加にします。△・未定・未回答の人は、出欠も未回答のままです"),
    "no": ("引き継がない", "全員が未回答から始まります"),
}
CONFIRM_CARRY_NO_NOTIFY = "お知らせを送らないので、回答を引き継いだことは出欠のパネルにだけ出ます。"
CONFIRM_CARD_CARRIED = "**日程の回答**　出欠に引き継ぎました（参加 {attend}・不参加 {absent}・未回答 {none}）"
CONFIRM_CARD_CARRIED_NONE = "**日程の回答**　出欠に引き継げる回答はありませんでした"
CONFIRM_SLOT_DESC = SLOT_COUNTS + "・未回答 {none}"
CONFIRM_STAR = "⭐ "
CONFIRM_DEADLINE_NAMES = {
    "none": "締切なし（開催の開始まで）",
    "day_before": "開催の前日 {hhmm}",
    "two_days": "開催の 2 日前 {hhmm}",
    "week": "開催の 1 週間前 {hhmm}",
}
CONFIRM_CARD_DATE = "**開催日**　{when}"
CONFIRM_CARD_DEADLINE = "**出欠の締切**　{when}（<t:{ts}:R>）"
CONFIRM_CARD_NO_DEADLINE = "**出欠の締切**　開催の開始まで"
CONFIRM_CARD_EARLY = "⚠ 日程の回答の締切（{when}）の前です。確定すると、日程の回答は締め切られます。"
CONFIRM_CARD_NOTE = "確定すると、スレッドに出欠のパネルを出します。対象者へのお知らせ（メンション）はまだ送りません。"
# 確定のモーダルの先頭の文と、確定しなかったときの先頭の行（09 §36.3、CH-033）
CONFIRM_MODAL_INTRO = "送信すると、選んだ候補で開催日を確定します。確かめの画面は出ません。"
CONFIRM_NOT_DONE = "⚠ 開催日はまだ確定していません。"
BTN_CONFIRM_EXEC = "この日で確定"
BTN_CONFIRM_CANCEL = "やめる"
CONFIRM_CANCELLED = "やめました。"
CONFIRM_DONE_HEAD = "### 開催日を確定しました"
CONFIRM_DONE_POSTED = "スレッドに出欠のパネルを出しました。{link}"
CONFIRM_DONE_LATER = "出欠のパネルは、この後スレッドに出します（30 秒ほど）。{link}"
CONFIRM_DONE_FAILED = "出欠のパネルを出せませんでした（{reason}）。運営に知らせました。{link}"

# 日程回答パネルの状態の描き分け（09 §28.6）
PANEL_POLL_CONFIRMED_HEAD = "### 日程調整　確定"
PANEL_POLL_ENDED_HEAD = "### 日程調整　終了"
PANEL_POLL_EXPIRED_HEAD = "### 日程調整　期限切れ"
PANEL_POLL_CANCELLED_HEAD = "### 日程調整　中止"
PANEL_CONFIRMED_LINE = "確定　{when}"
PANEL_CONFIRMED_V1 = "確定：{when}"
PANEL_CONFIRMED_MARK = "　✅ 確定"
PANEL_POLL_CONFIRMED_FOOT = "開催日が決まりました。出欠は、スレッドの出欠のパネルから答えてください。"
PANEL_POLL_ENDED_FOOT = "この予定は開始の時刻を過ぎました。"
PANEL_POLL_EXPIRED_FOOT = "開催日が決まらないまま、最後の候補日時を過ぎました。"
PANEL_POLL_CANCELLED_FOOT = "この募集は中止されました。"

# 出欠のパネル（09 §28.7）
PANEL_ATT_OPEN_HEAD = "### 出欠　受付中"
PANEL_ATT_CLOSED_HEAD = "### 出欠　締切済み"
PANEL_ATT_ENDED_HEAD = "### 出欠　終了"
PANEL_ATT_DECIDED = "開催日が決まりました。"
PANEL_ATT_CARRIED = (  # 09 §42.4
    "日程の回答を引き継いでいます（◎・○ は参加、× は不参加）。違うときは下のボタンで変えてください。"
)
PANEL_ATT_WHEN = "開催　{when}"
PANEL_ATT_DEADLINE = "締切　{when}（<t:{ts}:R>）"
PANEL_ATT_NO_DEADLINE = "締切　開催の開始まで"
PANEL_ATT_COUNTS = "参加 {attend}・未定 {undecided}・不参加 {absent}・未回答 {none}"
# 名簿つきの出欠のパネル（09 §39.1）
PANEL_ATT_ROSTER = "**{label} {count}**　{names}"
PANEL_ATT_ROSTER_COUNT = "**{label} {count}**"
PANEL_ATT_NONE_LABEL = "未回答"
PANEL_ATT_ICONS = "{label}の人のアイコン"
PANEL_ATT_OPEN_FOOT = "受付中です。下のボタンで答えてください。締切までは何度でも変えられます。"
PANEL_ATT_CLOSED_FOOT = "締切を過ぎたので、出欠の受付は終了しました。"
PANEL_ATT_ENDED_FOOT = "この予定は開始の時刻を過ぎました。"
ADMIN_ATT_PANEL_FAILED = "予定 {event}（{title}）の出欠のパネルを出せませんでした：{reason}。{link}"
PANEL_FAIL_LOCKED_POST = "スレッドがロックされているため、パネルを出せません"

# 出欠の回答（09 §28.8）
ATTEND_LABELS = {"attend": "参加", "absent": "不参加", "undecided": "未定"}
ATTEND_ENDED = "この予定は開始の時刻を過ぎたので、出欠の受付は終了しました。"
ATTEND_NOT_OPEN = "この予定の出欠は受け付けていません。"
ATTEND_LATE = "出欠の締切（{when}）を過ぎたので、受け付けていません。"
ATTEND_NOT_TARGET = "この予定の対象ではないため、出欠を答えられません。"
ATTEND_SAME = "すでに「{label}」で受け付けています。"
ATTEND_SAVED = (
    "「{label}」で受け付けました。締切（{when}）までは変えられます。パネルの集計には 30 秒ほどで反映されます。"
)
ATTEND_SAVED_NO_DEADLINE = (
    "「{label}」で受け付けました。開催の開始（{when}）までは変えられます。パネルの集計には 30 秒ほどで反映されます。"
)
ATTEND_YOU_NON_TARGET = "あなたはこの予定の対象ではありません。回答は「対象外」として集計されます。"

# 出欠の回答状況（09 §28.9）
ATT_STATUS_HEAD = "### {title} の出欠\n<t:{now}:f> 時点"
ATT_STATUS_NAMES = "{label} {count}：{names}"
ATT_STATUS_NONE = "{label} 0"
ATT_STATUS_COUNT = "{label} {count}"
ATT_STATUS_NOT_YET = "未回答（{n} 人）：{names}"
ATT_STATUS_OTHERS = "対象外の人の回答（{n} 人）：{names}"
ATT_STATUS_NOT_YET_COUNT = "未回答 {n} 人"
ATT_STATUS_OTHERS_COUNT = "対象外の回答 {n} 人"

# Q19（09 §28.13、D-54）
ANSWER_PART2_HINT = (
    f"6 件目以降の候補は、パネルの［回答する（6〜10）］か、このスレッドの `{CMD_ANSWER}` から答えてください。"
)

# 通知（09 §29.5・§29.7・§29.10、CH-024）
CONFIRM_CARD_NOTE_NOTIFY = "確定すると、スレッドに出欠のパネルを出し、対象者へお知らせ（メンション）を送ります。"
NOTIFY_POLL_REMINDER = (
    "**{title}** の日程の回答をお願いします。締切は {when}（<t:{ts}:R>）です。"
    "まだ答えていない候補があります。下の［回答する］から答えてください。"
)
NOTIFY_POLL_CLOSED_HEAD = "**{title}** の日程の回答を締め切りました（回答済み {n}／対象 {m} 人）。"
NOTIFY_POLL_CLOSED_TOP = "参加できる人が最も多い候補（同数なら △ が少なく ◎ が多いもの）：{slots}"
NOTIFY_POLL_CLOSED_SLOT = "{when}（" + SLOT_COUNTS + "）"
NOTIFY_POLL_CLOSED_MORE = "ほか {k} 件"
NOTIFY_POLL_CLOSED_NO_YES = "参加できるという回答はありませんでした。"
NOTIFY_POLL_CLOSED_TAIL = "下の［開催日を確定する］から開催日を決めてください。"
NOTIFY_UNCONFIRMED = (
    "**{title}** は日程の回答の締切（{deadline}）を過ぎましたが、開催日がまだ決まっていません。"
    "下の［開催日を確定する］から決めてください。最後の候補（{last}）を過ぎると期限切れになります。"
)
NOTIFY_CONFIRMED_POLL = "**{title}** の開催日が決まりました：{when}。"
NOTIFY_CONFIRMED_ATT = "**{title}**（{when}）の出欠を受け付けています。"
NOTIFY_CONFIRMED_ASK_POLL = "出欠を下のボタンで答えてください。{deadline}"
NOTIFY_CONFIRMED_ASK_ATT = "下のボタンで答えてください。{deadline}"
NOTIFY_CONFIRMED_ASK_CARRIED = (  # 09 §42.4
    "日程の回答を出欠に引き継ぎました（◎・○ は参加、× は不参加）。"
    "違う方と、△・未定・未回答だった方は、下のボタンで答えてください。{deadline}"
)
NOTIFY_DEADLINE = "締切：{when}（<t:{ts}:R>）"
NOTIFY_DEADLINE_NONE = "締切：開催の開始まで"
NOTIFY_ATT_REMINDER = (
    "**{title}**（{when}）の出欠をまだ答えていません。締切は {deadline}（<t:{ts}:R>）です。下のボタンで答えてください。"
)
NOTIFY_ATT_REMINDER_NO_DEADLINE = (
    "**{title}**（{when}）の出欠をまだ答えていません。開催の開始（{start}）までに、下のボタンで答えてください。"
)
# 開催前のリマインド（09 §35.4）
NOTIFY_EVENT_REMINDER = "**{title}** の開催が近づいています：{when}（<t:{ts}:R>）。参加と答えた方へのお知らせです。"
NOTIFY_EXPIRED = "**{title}** は開催日が決まらないまま、最後の候補日時（{last}）を過ぎたので、期限切れになりました。"
NOTIFY_CANCELLED = "**{title}** は中止になりました。"  # 09 §30.9
NOTIFY_LATE = "-# Bot が止まっていたため、遅れてお知らせしています（予定の時刻：{when}）。"
NOTIFY_FOOTER = "-# 通知番号：{nid}-{part}"
NOTIFY_CONTINUED = "（続き）"
NOTIFY_CREATOR_LEFT = "作成者（<@{user}> はサーバーにいません）"
NOTIFY_CREATOR_ERASED = "作成者の記録は消してあります"  # 09 §47.5
NOTIFY_KIND_NAMES = {
    "poll_reminder": "日程のリマインド",
    "poll_closed": "日程の締切のお知らせ",
    "unconfirmed_alert": "未確定の知らせ",
    "confirmed_notice": "確定のお知らせ",
    "attendance_reminder": "出欠のリマインド",
    "expired_notice": "期限切れの知らせ",
    "cancel_notice": "中止のお知らせ",
    "event_reminder": "開催前のリマインド",  # 09 §35.4
    "slots_changed_notice": "候補の変更のお知らせ",  # 09 §37.8（CH-044）
}
ADMIN_NOTIFY_FAILED = "予定 {event}（{title}）の通知（{kind}）を送れませんでした：{reason}。{link}"
NOTIFY_FAIL_UNCERTAIN_3 = "3 回試して届いたか確かめられませんでした"
NOTIFY_FAIL_RECONCILE = "届いたかを履歴で確かめられませんでした（{reason}）"
NOTIFY_FAIL_LOCKED = "スレッドがロックされているため、通知を送れません"
ADMIN_NOTIFY_CREATOR_LEFT = (
    "予定 {event}（{title}）の作成者がサーバーにいないため、スレッドの代わりにここへ出します：\n{text}"
)
ADMIN_NOTIFY_CREATOR_ERASED = (
    "予定 {event}（{title}）の作成者の記録を消してあるため、スレッドの代わりにここへ出します：\n{text}"  # 09 §47.5
)
ADMIN_RESTORE_HELD = (
    f"復元モードのため、次の通知を送っていません。内容を確かめてから `{CMD_ADMIN_RESUME}` で再開してください："
    "\n{items}"
)  # CH-028 で文を変えた（09 §33.3）
ADMIN_RESTORE_HELD_ITEM = "- 予定 {event}・{kind}・<t:{ts}:f>"
ADMIN_RESTORE_HELD_MORE = "- ほか {n} 件"

# 予定の管理（09 §30、CH-025）
PANEL_ATT_CANCELLED_HEAD = "### 出欠　中止"
PANEL_ATT_CANCELLED_FOOT = "この予定は中止されました。"
PANEL_REPLACED = "このパネルは使われなくなりました。新しいパネル：{link}"
MANAGE_UNCERTAIN = "Discord の応答が不確かでした"
MANAGE_TOO_LONG = "本文が長すぎます"
MANAGE_FAIL_LOCKED = "スレッドがロックされています"
MANAGE_FAIL_STARTER_GONE = "初投稿が見つかりません"
MANAGE_DENIED = "この募集を管理できるのは、この募集を作った人（今もその活動の募集担当である人）と運営だけです。"
MANAGE_ENDED = "この予定は終わっているので、管理の操作はできません。"
MANAGE_CANCELLED_ALREADY = "この募集は中止されています。"
MANAGE_CREATING = "この募集はまだ作成の途中です。"
MANAGE_STALE = "この入力画面は古くなっています。もう一度［管理］からお試しください。"
MANAGE_RACE = "他の操作と重なりました。もう一度［管理］からお試しください。"
MANAGE_MEMBER_UNAVAILABLE = "今は権限を確かめられません。少し待ってからもう一度お試しください。"
MANAGE_NO_THREAD = "この募集のスレッドがありません。"
MANAGE_CLOSED = "やめました。"
# メニュー（§30.2）
MANAGE_MENU_HEAD = "### 募集の管理"
MANAGE_STATE_POLL = "**状態**　日程調整中　締切 {when}（<t:{ts}:R>）"
MANAGE_STATE_POLL_PASSED = "**状態**　日程調整中　締切 {when}（<t:{ts}:R>）（締切済み）"
MANAGE_STATE_POLL_NONE = "**状態**　日程調整中　締切なし"
MANAGE_STATE_CONFIRMED = "**状態**　開催日 {when}　出欠の締切 {deadline}（<t:{ts}:R>）"
MANAGE_STATE_CONFIRMED_NONE = "**状態**　開催日 {when}　出欠の締切　開催の開始まで"
MANAGE_REMIND_ON = "**リマインド**　送ります"
MANAGE_REMIND_OFF = "**リマインド**　止めています"
BTN_MANAGE_DEADLINE = "締切を変更"
BTN_MANAGE_REMIND_OFF = "リマインドを止める"
BTN_MANAGE_REMIND_ON = "リマインドを再開する"
BTN_MANAGE_PANEL = "パネルを出し直す"
BTN_MANAGE_CANCEL = "中止する"
BTN_MANAGE_CLOSE = "やめる"
# 締切の変更（§30.3〜§30.5）
DEADLINE_MODAL_TITLE = "締切の変更"
DEADLINE_LABEL_POLL = "新しい日程の回答の締切"
DEADLINE_LABEL_ATT = "新しい出欠の締切"
DEADLINE_DESC_POLL = "例：11/30 21:00　日付だけなら {hhmm}。空にはできません"
DEADLINE_DESC_ATT = "例：11/30 21:00　日付だけなら {hhmm}。空にすると開催の開始まで"
DEADLINE_UNREADABLE = "締切を読み取れませんでした（例：11/30 21:00）。"
DEADLINE_NONEXISTENT = "その時刻はありません。別の時刻を入れてください。"
DEADLINE_POLL_EMPTY = "日程の回答の締切は空にできません。"
DEADLINE_PAST = "締切が過ぎています（{when}）。今より後の日時を入れてください。"
DEADLINE_AFTER_LAST = "締切は最後の候補（{when}）までにしてください。"
DEADLINE_AFTER_START = "出欠の締切は開催の開始（{when}）までにしてください。"
DEADLINE_SAME = "今の締切と同じです。"
DEADLINE_CARD_HEAD = "### 締切の変更\nこの内容で変更します。確かめてから［この締切に変更］を押してください。"
DEADLINE_WHICH_POLL = "日程の回答の締切"
DEADLINE_WHICH_ATT = "出欠の締切"
DEADLINE_CARD_WHICH = "**変える締切**　{which}"
DEADLINE_CARD_OLD = "**今の締切**　{when}"
DEADLINE_CARD_NEW = "**新しい締切**　{when}（<t:{ts}:R>）"
DEADLINE_CARD_NEW_PLAIN = "**新しい締切**　{when}"
DEADLINE_NONE_POLL = "なし"
DEADLINE_NONE_ATT = "開催の開始まで"
DEADLINE_CARD_REOPEN = "締切を過ぎていたので、変更すると回答の受付を再開します。"
DEADLINE_CARD_AFTER_FIRST = "⚠ 新しい締切は最初の候補（{when}）より後です。"
DEADLINE_CARD_REMIND = "リマインドは新しい締切に合わせて予約し直します。"
BTN_DEADLINE_EXEC = "この締切に変更"
DEADLINE_DONE_HEAD = "### 締切を変更しました"
DEADLINE_DONE_LINE = "**{which}**　{when}（<t:{ts}:R>）"
DEADLINE_DONE_LINE_PLAIN = "**{which}**　{when}"
DEADLINE_DONE_REOPENED = "回答の受付を再開しました。"
DEADLINE_DONE_PANEL = "パネルは 30 秒ほどで新しい締切に変わります。"
DEADLINE_DONE_STARTER_FAILED = "初投稿に締切の変更を書き足せませんでした（{reason}）。"
STARTER_DEADLINE_NOTE = "**締切は {when} に変わりました。**"
STARTER_DEADLINE_NOTE_PREFIX = "**締切は "
STARTER_DEADLINE_NOTE_SUFFIX = "に変わりました。**"
# リマインド（§30.6）
REMIND_ALREADY_OFF = "リマインドはもう止めています。"
REMIND_ALREADY_ON = "リマインドはもう送る設定です。"
REMIND_OFF_DONE = "リマインドを止めました。締切・確定・中止のお知らせは今までどおり送ります。"
REMIND_ON_DONE = "リマインドを再開しました。今より後のリマインドを {n} 件予約しました。"
REMIND_ON_DONE_NONE = "リマインドを再開しました。今より後に送るリマインドはありません。"
# パネルの出し直し（§30.7）
REPOST_DONE = "パネルを出し直しました。{link}"
REPOST_OLD_FAILED = "古いパネルを書き換えられませんでした（{reason}）。"
REPOST_FAILED = "パネルを出せませんでした（{reason}）。"
REPOST_UNCERTAIN = (
    "パネルを出せたか確かめられませんでした。少し待ってからスレッドを見て、無ければもう一度お試しください。"
)
# 中止（§30.8）
CANCEL_CARD_HEAD = "### 募集の中止\n{title} を中止します。中止は取り消せません（必要なら作り直してください）。"
CANCEL_CARD_STATE_POLL = "**状態**　日程調整中（回答 {done}／{n} 人）"
CANCEL_CARD_STATE_CONFIRMED = "**状態**　開催日 {when}（出欠 {done}／{n} 人）"
CANCEL_CARD_EFFECT = (
    "中止すると、回答の受付を止めてパネルのボタンを外し、まだ送っていない通知を取り消します。"
    "スレッドの題名の先頭に「【中止】」を付けます。"
)
CANCEL_CARD_NOTIFY = "［中止して対象者に知らせる］を押すと、対象者 {n} 人へメンションでお知らせします。"
BTN_CANCEL_NOTIFY = "中止して対象者に知らせる"
BTN_CANCEL_SILENT = "中止する（知らせない）"
CANCEL_DONE_HEAD = "### 募集を中止しました"
CANCEL_DONE_NOTIFY = "対象者 {n} 人にお知らせします（スレッドへメンション）。"
CANCEL_DONE_SILENT = "対象者へのお知らせは送りません。"
CANCEL_DONE_PANEL = "パネルは 30 秒ほどで中止の表示に変わります。"
CANCEL_DONE_RENAME_FAILED = "スレッドの題名を変えられませんでした（{reason}）。"
CANCEL_DONE_STARTER_FAILED = "初投稿を書き換えられませんでした（{reason}）。"
CANCEL_TITLE_PREFIX = "【中止】"
CANCEL_STARTER_LINE = "**【中止】この募集は中止されました。**"
CANCEL_STARTER_MARK = "**【中止】"

# 対象者の編集・/event list（09 §31、CH-026）
BTN_MANAGE_TARGETS = "対象者を編集"
TARGETS_MODAL_TITLE = "対象者の編集"
TARGETS_ROLES_LABEL = "対象のロール"
TARGETS_ADD_LABEL = "足す人"
TARGETS_ADD_DESC = "この予定の対象に加える人。ロールに関係なく残ります"
TARGETS_DEL_LABEL = "外す人"
TARGETS_DEL_DESC = "この予定の対象から外す人。取り込み直しても戻りません"
TARGETS_PEOPLE_PLACEHOLDER = "名前で検索して選ぶ"  # 09 §31.3（CH-034）
TARGETS_OUT_OF_RANGE = "（今の設定の範囲外）"
TARGETS_BOTH = "同じ人を「足す人」と「外す人」の両方に入れています。"
TARGETS_FETCH_FAILED = "対象者を取得できませんでした。少し待ってからもう一度お試しください。"
TARGETS_ZERO = "対象者が 0 人になります。ロールか個人を指定してください。"
TARGETS_COUNTING = "対象者を数えています…"  # 09 §36.5（CH-033）
TARGETS_DRAFT_GONE = "この画面は使えなくなりました。もう一度［管理］からお試しください。"
TARGETS_CARD_HEAD = "### 対象者の編集\nこの内容で変更します。確かめてから［この内容で変更］を押してください。"
TARGETS_CARD_ROLES = "**対象のロール**　{names}"
TARGETS_ROLES_SAME = "（変更なし）"
TARGETS_CARD_ADDED = "**新しく対象になる人**　{n} 人（個別に足す {a} 人・ロールから {r} 人）"
TARGETS_CARD_REMOVED = "**対象外になる人**　{m} 人（個別に外す {d} 人・ロールから外れた {s} 人）"
TARGETS_CARD_COUNT = "**対象者**　{before} → {after} 人"
TARGETS_CARD_HIDDEN = "うち {h} 人は投稿先を見られません。"
TARGETS_CARD_SKIPPED = "足せない人 {k} 人（サーバーにいない・Bot）。"
TARGETS_CARD_KEEP_ANSWERS = "対象外になった人の回答は消さず、「対象外」として数えます。"
BTN_TARGETS_EXEC = "この内容で変更"
TARGETS_DONE_HEAD = "### 対象者を変更しました"
TARGETS_DONE_COUNT = "**対象者**　{before} → {after} 人（新しく {n} 人・対象外 {m} 人）"
TARGETS_DONE_PANEL = "パネルは 30 秒ほどで新しい人数に変わります。"
EVENT_LIST_HEAD = "### 受付中の予定"
EVENT_LIST_LINE = "・{title}（<#{thread}>）　{state}　{due} <t:{ts}:R>　あなた：{mine}"
EVENT_LIST_STATE = {"polling": "日程調整", "confirmed": "出欠"}
EVENT_LIST_DEADLINE = "締切"
EVENT_LIST_START = "開始"
EVENT_LIST_MINE = {
    "none": "未回答",
    "partial": "途中",
    "done": "回答済み",
    "other": "対象外",
}
EVENT_LIST_MORE = "ほか {n} 件あります。"
EVENT_LIST_EMPTY = "受付中の予定はありません。"

# 日次の処理（09 §32.8、CH-027）
ADMIN_BACKUP_FAILED = (
    "DB のバックアップを取れませんでした（{reason}）。"
    "今回は保存期間を過ぎた記録の削除を行いません。次は明日 {time} に取ります。"
)
ADMIN_BACKUP_PRUNE_FAILED = (
    "DB のバックアップは取れましたが、古いバックアップを消せませんでした（{reason}）。"
    "置き場所の空きを確かめてください。"
)
ADMIN_PURGE_FAILED = "保存期間を過ぎた記録の削除に失敗しました（{reason}）。明日もう一度行います。"
ADMIN_EXPIRE_FAILED = "期限の切れた相談・提案の片付けに失敗しました（{reason}）。明日もう一度行います。"
ADMIN_STALE_CREATING = "作成の途中で止まった募集があります（1 日以上たっています）。投稿を確かめてください："
STALE_LINE = "- 予定 {event}「{title}」作成者 <@{user}>（{created}）{link}"
STALE_NO_THREAD = "スレッドなし"
STALE_MORE = "ほか {n} 件あります。"

# 運営の操作（09 §33.9、CH-028）
ADMIN_STATUS_HEAD = "### Bot の状態"
ADMIN_STATUS_UPTIME = "・稼働：<t:{ts}:R> から（起動 <t:{ts}:f>）"
ADMIN_STATUS_CONNECTED = "・Discord：接続中（最後の受信 <t:{ts}:R>）"
ADMIN_STATUS_DISCONNECTED = "・Discord：切れています（最後の受信 <t:{ts}:R>）"
ADMIN_STATUS_RESTORE_OFF = "・復元モード：なし"
ADMIN_STATUS_RESTORE_ON = (
    "・復元モード：あり。予約時刻を過ぎて止まっている通知 {n} 件。"
    f"内容を確かめてから `{CMD_ADMIN_RESUME}` で再開してください"
)
ADMIN_STATUS_EVENTS = (
    "・予定：作成途中 {creating}・日程調整 {polling}・出欠 {confirmed}・終了 {closed}"
    "・期限切れ {expired}・中止 {cancelled}"
)
ADMIN_STATUS_ANSWERS = "・回答：日程 {slot} 件・出欠 {att} 件"
ADMIN_STATUS_NOTIFY = (
    "・通知：送る予定 {scheduled} 件（うち時刻を過ぎたもの {overdue} 件）・送信中 {sending} 件・失敗 {failed} 件"
)
ADMIN_STATUS_DAILY = "・日次の処理：最後 {last}・次 {next}"
ADMIN_STATUS_DAILY_NONE = "まだありません"
ADMIN_STATUS_DAILY_SOON = "次の走査（{sec} 秒以内）"
ADMIN_STATUS_BACKUP = "・最新のバックアップ：{name}（<t:{ts}:f>）"
ADMIN_STATUS_BACKUP_NONE = "・最新のバックアップ：見つかりません"
ADMIN_STATUS_BACKUP_UNREADABLE = "・最新のバックアップ：置き場所を読めませんでした"
ADMIN_STATUS_STALE = "・作成途中のまま 1 日を過ぎた予定：{n} 件"
ADMIN_STATUS_STALE_HINT = "（下の選択肢から消せます。スレッドは消しません）"
ADMIN_STATUS_FAILED = "状態を読めませんでした（{reason}）。"
ADMIN_STALE_PLACEHOLDER = "消す予定を選んでください"
ADMIN_STALE_OPTION = "予定 {event}「{title}」"
ADMIN_STALE_OPTION_DESC = "作成 {created}・作成者 {creator}"
ADMIN_NOT_RESTORE = "復元モードではありません。通知は普通に送っています。"
ADMIN_RESUME_CONFIRM = (
    "### 通知の再開\n"
    "復元モードを解除して、通知の送信を再開します。"
    "予約時刻を過ぎた通知 {overdue} 件は送らずに飛ばします（元に戻せません）。"
    "送信の途中だった通知 {sending} 件は、送れていたかを確かめてから続けます。\n"
    "件数はカードを出した時点のものです。押した時点で数え直します。"
)
ADMIN_RESUME_DONE = (
    "### 通知を再開しました\n"
    "復元モードを解除しました。予約時刻を過ぎた通知 {n} 件を飛ばしました。"
    "次の走査（{sec} 秒以内）から通知を送ります。"
)
ADMIN_RESUME_ALREADY = "もう解除されています。"
ADMIN_RESTORE_RESUME_FAILED = "解除に失敗しました（{reason}）。もう一度お試しください。"
ADMIN_MEMBER_UNAVAILABLE = "運営かを確かめられませんでした。少し待ってからもう一度お試しください。"
ADMIN_CLOSED = "やめました。"
BTN_ADMIN_RESUME = "再開する"
BTN_ADMIN_CLOSE = "やめる"
BTN_ADMIN_DELETE = "消す"
ADMIN_PANELS_MISSING = "パネルが見つからない予定があります（自動では出し直しません）："
ADMIN_PANELS_GONE = "- 予定 {event}「{title}」パネルが消えています：{link}"
ADMIN_PANELS_NONE = "- 予定 {event}「{title}」パネルがありません：{link}"
ADMIN_PANELS_NO_THREAD = "- 予定 {event}「{title}」スレッドが見つかりません"
ADMIN_PANELS_MORE = "ほか {n} 件あります。"
ADMIN_REPOST_LABEL = "予定 {event} のパネルを出し直す"
ADMIN_EVENT_GONE = "この予定はもうありません。"
ADMIN_REPOST_ALREADY = "パネルはもう出し直されています。もう一度消えているなら、Bot を再起動すると確かめ直します。"
ADMIN_DELETE_CONFIRM = (
    "### 作成途中の予定を消す\n"
    "予定 {event}「{title}」を消します。DB の記録（候補・対象者・回答・通知の予約を含む）だけを消し、"
    "Discord のスレッドは残します（元に戻せません）。"
)
ADMIN_DELETE_THREAD = "スレッド：{link}"
ADMIN_DELETE_NOT_STALE = "この予定はもう作成途中ではありません（作成が進んだか、消されています）。"
ADMIN_DELETE_INFLIGHT = "この予定は今、作成の処理が動いています。少し待ってからもう一度お試しください。"
ADMIN_DELETE_DONE_THREAD = "予定 {event} を消しました。スレッドは残っています：{link}（不要なら手で消してください）"
ADMIN_DELETE_DONE = "予定 {event} を消しました。"
ADMIN_DELETE_FAILED = "消せませんでした（{reason}）。"

# 1 人分の記録を消す（09 §47.8、CH-094）
ERASE_WORD = "消去"
ERASE_BAD_INPUT = "利用者は、メンション（@名前）か ID（17〜20 桁の数字）だけで指定してください。"
ERASE_CARD_HEAD = "### 1 人分の記録を消す"
ERASE_CARD_TARGET = "対象：<@{user}>"
ERASE_CARD_LEAD = "Bot が持っている次の記録を消すか、誰のものか分からない形にします。元に戻せません。"
ERASE_DONE_HEAD = "### 記録を消しました"
ERASE_DONE_LEAD = "次の記録を消したか、誰のものか分からない形にしました。"
ERASE_COUNTS = (
    "・日程の回答：{slots} 件",
    "・出欠：{attendance} 件",
    "・対象者の登録：{targets} 件",
    "・相談：{conversations} 件",
    "・下書き：{proposals} 件",
    "・運営への相談：{support} 件",
    "・作った募集：{events} 件（うち進行中 {events_open} 件）",
    "・操作の記録：{actions} 件",
    "・AI の利用の記録：{usage} 件",
    "・そのほか（通知の宛先・ほかの人の下書き・履歴の中の ID）：{others} 件",
)
ERASE_COUNTS_NOTE = "件数はカードを出した時点のものです。消すときに数え直します。"
ERASE_EVENTS_KEEP = "作った募集は止めず、作成者を匿名にして続けます。以後の管理は運営だけができます。"
ERASE_REMAINS_HEAD = "**残るもの**（この操作では消えません）"
ERASE_REMAINS = (
    "・バックアップ：日次は {generations} 回分。移行前や手で取った控え・復元のときに退避した DB・別の機器への複製は、"
    "それより長く残ることがあります。控えから戻すと記録も戻ります",
    "・ログ：ファイルは 30 日で消えます。コンテナの出力は古い分から消えます",
    "・Discord の投稿：募集の初投稿・通知のメンション・運営への相談・公開の相談への返答・運営ログの知らせ",
    "・ほかの人が書いた文章に出てくる名前・メンション",
)
ERASE_LINKS_HEAD = "**本人の募集のスレッドと、運営への相談の投稿**（新しい順。要るなら手で消してください）"
ERASE_LINKS_MORE = "続きは次のメッセージに出します。"
ERASE_LINKS_REST = "ほか {n} 件"
ERASE_KEEP_NOTE = (
    "**依頼の控え（誰の・いつ）を、バックアップが入れ替わるまで Bot の外に持っておいてください。**"
    "控えから戻したときは、通知を再開する前にもう一度この操作をしてください。"
)
ERASE_NOTHING = "この利用者の記録はありません。"
ERASE_SCRUB_RETRIED = "前の消去のファイルの片付けをやり直し、済みました。"
ERASE_SCRUB_LATER = "ファイルの片付けは後でやり直します（次の日次の処理か、もう一度この命令を流したとき）。"
ERASE_BUSY_AFTER = (
    "消している間に本人の利用があり、新しい記録が残ったかもしれません。少し待ってもう一度流してください。"
)
ERASE_BLOCKED_WORKING = (
    "この利用者の募集の作成か運営への相談が途中なので、まだ消せません。少し待ってからやり直してください。"
    f"残り続けるなら Bot を再起動してください。作成から 1 日を過ぎた予定は `{CMD_ADMIN_STATUS}` から消せます。"
)
ERASE_BLOCKED_SENDING = (
    "この利用者を宛先に含む通知を送っている途中なので、まだ消せません。少し待ってからやり直してください。"
    f"復元モードの間は、先に `{CMD_ADMIN_RESUME}` をしてください。"
)
ERASE_BLOCKED_AI = "この利用者の AI への相談が動いているので、まだ消せません。少し待ってからやり直してください。"
ERASE_WRONG_WORD = "「{word}」と入力されなかったので、何も消していません。やり直すには［{button}］を押してください。"
ERASE_FAILED = "消せませんでした（{reason}）。何も変えていません。もう一度お試しください。"
ERASE_MODAL_TITLE = "記録の消去"
ERASE_MODAL_LABEL = "確認のため「消去」と入力してください"
ERASE_MODAL_DESC = "元に戻せません。"
BTN_ERASE_OPEN = "消去へ進む"

# 候補日時の追加・削除（09 §37、CH-044）
BTN_MANAGE_SLOTS = "候補を編集"
SLOTS_MODAL_TITLE = "候補の編集"
SLOTS_ADD_LABEL = "足す候補"
SLOTS_ADD_DESC = "1 行に 1 つ。例：12/20 19:00。足さないなら空のまま"
SLOTS_DEL_LABEL = "消す候補"
SLOTS_DEL_DESC = "選んだ候補と、その候補への回答を消します"
SLOTS_DEL_PLACEHOLDER = "消す候補を選ぶ（消さないなら空のまま）"
SLOTS_DEL_OPTION = "候補 {n}　{when}"
SLOTS_NOT_POLLING = "候補を変えられるのは、日程を調整している間だけです。"
SLOTS_CLOSED = "日程の回答の締切を過ぎています。候補を変えるには、先に［締切を変更］で締切を延ばしてください。"
SLOTS_STALE = "この入力画面は古くなっています（候補が変わりました）。もう一度［管理］からお試しください。"
SLOTS_ERR_SAME = "{when} は今の候補と同じ日時です。"
SLOTS_ERR_PAST = "{when}：過去の日時です"
SLOTS_ERR_MORE = ERR_LINES_MORE  # 募集のモーダルと同じ文（CH-045）
SLOTS_ERR_NOTHING = "足す候補も消す候補もありません。"
SLOTS_ERR_ALL = "候補を全部は消せません。中止するときは［中止する］を使ってください。"
SLOTS_ERR_MAX = "候補は {max} 件までです（変更の後は {n} 件になります）。"
SLOTS_ERR_NO_FUTURE = "これから先の候補が残りません。今より後の候補を 1 つ以上残すか、足してください。"
SLOTS_ERR_DEADLINE = (
    "残る最後の候補（{last}）が締切（{deadline}）より前になります。先に［締切を変更］で締切を早めてください。"
)
SLOTS_CARD_HEAD = "### 候補の編集\nこの内容で変更します。確かめてから下のボタンを押してください。"
SLOTS_CARD_ADD = "**足す候補**　{items}"
SLOTS_CARD_DEL = "**消す候補**　{items}"
SLOTS_CARD_NONE = "なし"
SLOTS_CARD_DEL_ITEM = "候補 {n} {when}（回答 {k} 人）"
SLOTS_CARD_COUNT = "**候補の数**　{before} → {after} 件"
SLOTS_CARD_LOSE = "⚠ 消す候補への回答 {k} 件（{p} 人。対象外の人の回答を含む）も消えます。元に戻せません。"
SLOTS_CARD_SPLIT = "回答の入力画面が 1 つから 2 つ（1〜5 件目と 6 件目から）に分かれます。"
SLOTS_CARD_MERGE = "回答の入力画面が 2 つから 1 つにまとまります。"
SLOTS_CARD_BEFORE_DEADLINE = "⚠ 足す候補のうち {m} 件は締切（{deadline}）より前です。"
SLOTS_CARD_FAR = "⚠ 半年以上先の候補があります。年を確かめてください。"
SLOTS_CARD_PARTIAL = "全部の候補に答えた人も、足した候補に答えるまでは「回答の途中」になります。"
BTN_SLOTS_EXEC_NOTIFY = "変更して知らせる"
BTN_SLOTS_EXEC_SILENT = "変更する（知らせない）"
BTN_SLOTS_EXEC = "この内容で変更"
SLOTS_DRAFT_GONE = "この画面は使えなくなりました。もう一度［管理］からお試しください。"
SLOTS_DONE_HEAD = "### 候補を変更しました"
SLOTS_DONE_COUNT = "**候補の数**　{before} → {after} 件（足した {a} 件・消した {d} 件）"
SLOTS_DONE_LOST = "消した候補への回答 {k} 件も消しました。"
SLOTS_DONE_NOTIFY = "対象者のうち、まだ答えていない候補がある人にお知らせを送ります。"
SLOTS_DONE_NOT_NOTIFIED = "締切を過ぎていたので、お知らせは送りませんでした。"
SLOTS_DONE_PANEL = "パネルは 30 秒ほどで新しい候補に変わります。"
SLOTS_DONE_STARTER_FAILED = "初投稿に注を足せませんでした（{reason}）。"
STARTER_SLOTS_NOTE = "**候補日時が変わりました。最新の候補はパネルを見てください。**"
NOTIFY_SLOTS_CHANGED = (
    "**{title}** の候補日時が変わりました。まだ答えていない候補があります。"
    "締切は {when}（<t:{ts}:R>）です。下の［回答する］から答えてください。"
)
NOTIFY_SLOTS_CHANGED_NO_DEADLINE = (
    "**{title}** の候補日時が変わりました。まだ答えていない候補があります。下の［回答する］から答えてください。"
)
