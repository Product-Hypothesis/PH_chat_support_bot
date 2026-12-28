# 導入の手順

コマンドは、Bot を動かす Linux の機械（NAS なら SSH で入った先）で流します。root ではない、ふだんの利用者で流してください。

## 1. Discord のアプリを作る

1. [開発者ポータル](https://discord.com/developers/applications)で［New Application］を押し、名前を付けます。
2. 「Bot」の画面で［Reset Token］を押し、出てきたトークンを控えます。トークンは Bot の合い鍵です。どこにも貼らないでください。
3. 同じ画面の「Privileged Gateway Intents」で **Server Members Intent** をオンにします。Message Content と Presence はオフのままにします。
4. ほかの人が勝手に招待できないように、「Installation」の画面の「Install Link」を None にしてから、「Bot」の画面の「Public Bot」をオフにします。
5. 「General Information」の「Interactions Endpoint URL」は**空のまま**にします。何か入れると、ボタンも命令も動かなくなります。
6. 「OAuth2」の URL を作る所で、スコープの `bot` と `applications.commands` を選び、次の権限を付けて URL を作ります。URL を開いて、自分のサーバーに招待します。
   - チャンネルを見る・メッセージを送信・スレッドでメッセージを送信・メッセージ履歴を読む・埋め込みリンク・ファイルを添付・アプリコマンドを使う
   - 数で入れるなら `277025508352`。「管理者」は付けないでください。
7. プライバシーポリシーを用意し、「General Information」の「Privacy Policy URL」に書きます。ひな型は [privacy_template.md](privacy_template.md) です。

## 2. サーバーに用意するもの

| もの | 決まり |
|---|---|
| 運営の役職（ロール） | Bot の管理の命令を使う人に付けます |
| 案内チャンネル | Bot がボタンの付いた案内を置きます。みんなが書き込めるようにします（書き込めないと、Bot に話しかけられません） |
| 運営ログのチャンネル | 起動や失敗の知らせが出ます。運営だけが見られるようにします |
| 相談の届け先のチャンネル | ［運営に相談］が届きます。運営だけが見られるようにします |

運営だけが見られるチャンネルは、そのままでは Bot にも見えません。チャンネルの権限に Bot を足してください。

Discord の「ユーザー設定 → 詳細設定」で「開発者モード」をオンにすると、サーバー・役職・チャンネルを右クリックして「ID をコピー」できます。

## 3. 置き場所を作る

`<リポジトリの URL>` は、このページの置いてあるリポジトリの URL です。

```bash
git clone <リポジトリの URL> PH_chat_support_bot
cd PH_chat_support_bot
mkdir -p data backups secrets
chmod 700 data backups secrets
cp .env.example secrets/bot.env
chmod 600 secrets/bot.env
cp config/settings.starter.yaml config/settings.yaml
printf 'BOT_UID=%s\nBOT_GID=%s\n' "$(id -u)" "$(id -g)" > .env
```

- `.env` と `secrets/bot.env` は別のファイルです。`.env` は Docker の設定で、トークンは書きません。
- 最後の行は、コンテナの中の Bot を、あなたと同じ利用者で動かすためのものです。これが無いと、`data/` に書けずに止まることがあります。
- `data/` は、機械の中のディスクに置いてください。ネットワーク越しの共有フォルダ（SMB・NFS）に置くと、データベースが壊れるおそれがあります。

### 保存するデータの保護

**Bot は、保存するデータを暗号化しません。** [Discord の開発者規約](https://support-dev.discord.com/hc/en-us/articles/8562894815383-Discord-Developer-Terms-of-Service)の 5 節は、API で得たデータを守るための合理的な努力に、保存時の暗号化を含めています（公式の文書リポジトリにある 2024-07-08 発効の版で、2026-12-29 に確認）。この義務は、Bot を動かすあなたにかかります。次の場所を、暗号化したディスクかフォルダに置いてください。

| 場所 | 入っているもの | すること |
|---|---|---|
| `data/` | 回答・相談などのデータベースとログ | 暗号化する。自分だけが読めるようにする（上の `chmod 700`） |
| `backups/` | 毎日の控え、更新の前の控え、復元のときに退避したデータベース | 同じ。退避したものは、落ち着いたら消す |
| `secrets/` と `.env` | トークンと API キー | 同じ。控えや写しにも入れるなら、その写しも守る |
| Docker のログ | 動作の記録。人の ID や書き込みの一部が入ることがある | Docker がデータを置くディスク（Linux のふつうの設定では `/var/lib/docker`）も暗号化する |
| 別の機械への写し | 上と同じ | 写す先も暗号化し、要らなくなったら消す |
| 「消してほしい」という依頼の控え | だれが、いつ頼んだか（§11） | Bot の外の、運営だけが見られる場所に置き、要らなくなったら捨てる |

これは法律の助言ではありません。規約は変わるので、最新のものをご自身で確かめてください。

## 4. トークンと設定を書く

1. `secrets/bot.env` の `DISCORD_TOKEN=` の後ろに、トークンを書きます。引用符で囲みません。
2. `config/settings.yaml` の、`100000000000000001` のような仮の ID を、§2 で控えた ID に書き換えます。初めに書き換えるのは 5 か所です。
   - `guild_id`（サーバー）・`admin_role_ids`（運営の役職）・`guide_channel_id`（案内）・`admin_log_channel_id`（運営ログ）・`support` の `handoff_channel_id`（相談の届け先）
   - ID と時刻は、必ず引用符で囲みます。
3. **相談の届け先と運営ログのチャンネルを、運営でない人が見られないことを確かめます。** 相談には、人間関係などの個人的な話が書かれることがあります。
   - `@everyone` と、参加者の持つ役職のどちらからも「チャンネルを見る」を外し、運営の役職と Bot だけに付けます。
   - 運営の役職を持たないアカウント（ふつうの参加者に頼んでもかまいません）で、2 つのチャンネルが一覧に出ないことを見ます。
   - 届け先が `@everyone` に見えるか、それを確かめられないとき、Bot は［運営に相談］を送りません。**ほかの役職で見せているときは、それが参加者の全員が持つ役職でも、送信は止まりません**（起動のときに、見られる人数を運営ログに出します）。権限や役職を変えたら、もう一度確かめてください。

## 5. 確かめて、起動する

```bash
docker compose build
docker compose run --rm bot python -m app.check_settings
```

「設定に誤りはありません」と出るまで直します。このコマンドは設定のファイルだけを見るので、Discord にはつなぎません。`secrets/bot.env` が無いと、確かめる前に Docker が止めます。

```bash
docker compose up -d
docker compose logs --tail 50
```

起動すると、運営ログのチャンネルに「起動しました」と権限の検査の結果が、案内チャンネルにボタンの付いた案内が出ます。権限が足りないと書いてあったら、書かれたチャンネルの権限に Bot を足し、`docker compose restart` で起動し直します。

`/運営` の命令は、初めは「サーバー管理」の権限を持つ人にだけ見えます。運営の役職の人に見せるには、サーバー設定の「連携サービス」で、この Bot の命令の権限を運営の役職に与えます。

## 6. 活動を足す

活動は、募集と案内の単位です（ゲームごと・集まりごと）。`config/settings.yaml` の `activities` に書きます。書き方は、そのファイルの中のコメントにあります。

- 募集の投稿先には、フォーラムのチャンネルが要ります。先に作り、Bot が見られて書き込めるようにします。
- 直したら §5 の確認のコマンドを流し、`docker compose restart` で反映します。

変えられる項目は、全部 [config/settings.starter.yaml](../config/settings.starter.yaml) に入っています。

## 7. 自分のサーバーの手引きを足す

`manuals/` に Markdown のファイルを置くと、1 分ほどで取り込まれます。`manuals/discord_basics/` と `manuals/bot_usage/` は同梱の手引きなので、その外（例：`manuals/my_server/`）に置きます。

```markdown
---
id: my-server-rules
title: このサーバーの決まり
visibility: public
---

## ゲームの募集の立て方

ゲームの募集を立てたいときに使います。募集の担当の人が、案内チャンネルの［募集を作る］から作ります。
```

- `id` は、英小文字・数字・ハイフンで、ほかの文書と重ならないようにします。`discord-basics-`・`usage-bot-` で始めません。
- `visibility` は `public`（全員）・`admins`（運営だけ）のどちらかから始めるのが簡単です。
- 話題ごとに `## 見出し` を立て、1 つの節だけで読めるように書きます。
- 秘密や個人の連絡先は書かないでください。AI を使うと、手引きの本文が Claude の API に送られます（`admins` の文書も含みます）。

## 8. 更新

```bash
git pull
docker compose build
docker compose run --rm bot python -m app.check_settings
docker compose up -d
```

- データベースの形が変わる更新では、起動のときに控え（`backups/pre-migrate-…`）を取ってから、自動で直します。その後で前の版に戻すと、起動しません（終了コード 4）。
- 更新で設定の項目が増えると、確認のコマンドが「必須の項目がありません」と出します。`config/settings.starter.yaml` を見て足してください。

## 9. バックアップと復元

毎日 1 回（`backup.time`）、`backups/` に控えを取り、新しい 14 個を残します。同じディスクが壊れると一緒に失われるので、`backups/`・`config/`・`secrets/`・自分で書いた手引きを、ときどき別の機械にも写してください。

控えから戻すと、控えの後の回答とお知らせの記録は失われます。**この手順では、ファイルを消しません。** 途中で止まっても、今のデータベースは `data/` か退避先に残ります。

1. 控えの名前を確かめます（新しい順）。

```bash
ls -lt backups/ | head -20
```

2. 1 行目の `bot-….sqlite3` を戻す控えの名前に書き換えて、全部を一度に流します。控えを別の名前で写して壊れていないかを確かめ、それから今のデータベースを退避して入れ替えます。

```bash
name="bot-….sqlite3"
saved="backups/restore_saved_$(date +%Y%m%d-%H%M%S)"
restore() {
  [ -f "backups/$name" ] || { echo "控えが見つかりません：$name"; return 1; }
  [ -e data/bot.sqlite3 ] || { echo "data/bot.sqlite3 がありません（前の復元が途中かもしれません）"; return 1; }
  cp "backups/$name" data/restore_new.sqlite3 || return 1
  docker compose run --rm bot python -c "import sqlite3; c = sqlite3.connect('file:/app/data/restore_new.sqlite3?mode=ro&immutable=1', uri=True); assert c.execute('PRAGMA integrity_check').fetchone() == ('ok',); assert c.execute('SELECT count(*) FROM sqlite_master').fetchone()[0] > 0" || return 1
  docker compose stop || return 1
  mkdir "$saved" && chmod 700 "$saved" || return 1
  echo "退避を始めます：$saved"
  for f in bot.sqlite3 bot.sqlite3-wal bot.sqlite3-shm; do
    if [ -e "data/$f" ]; then mv "data/$f" "$saved/" || return 1; fi
  done
  touch data/RESTORED || return 1
  mv data/restore_new.sqlite3 data/bot.sqlite3 || return 1
}
if restore; then echo "用意できました"; else echo "途中で止まりました。何も消さず、起動もしないでください"; fi
```

3. **「用意できました」と出たときだけ**、起動します。

```bash
docker compose up -d
```

4. `/運営 状態` を開いて、中身を確かめます。`data/RESTORED` は復元したことを Bot に知らせる印で、これがあると、古いお知らせを送り直さないように、お知らせを止めて起動します。
5. 控えの後に「記録の消去」をした人がいれば、その人の記録も戻っています。依頼の控えを見て、**お知らせを再開する前に**消去をやり直します（§11）。「通知を送っている途中」と断られた人だけは、6 のすぐ後にやり直します。ほかの理由で断られたら、少し待つか `docker compose restart` をして、6 の前に済ませます。
6. `/運営 通知の再開` でお知らせを戻します。

今までのデータベースは `backups/restore_saved_<日時>/` にあります。個人の情報が入っているので、ほかの控えと同じように守り、落ち着いたら手で消してください。

### 「途中で止まりました」と出たとき

**「data/bot.sqlite3 がありません」と出たとき**：起動しないでください。`ls -d backups/restore_saved_*` で退避先があれば、前の復元が途中で止まっています。下の「退避を始めます」が出ているときの手順で、先に元へ戻します。ディスクの故障などで、もともと失われているときだけ、2 の `[ -e data/bot.sqlite3 ]` の行を消して流します。

**どちらも出ていないとき**：今のデータベースには触れていません。出ている誤りを直して 2 をやり直すか、復元をやめるなら `docker compose up -d` で元のまま起動します。

**「退避を始めます」が出ているとき**：起動も、2 の流し直しもしないでください（空のまま起動すると、新しい空のデータベースが作られます）。元に戻すには、1 行目を「退避を始めます：」の後に出た場所に書き換えて、次を流します（2 と同じ画面でも、必ず書き換えます）。同じ名前のファイルが `data/` に 1 つでもあれば、何も動かさずに止まります。

```bash
saved="backups/restore_saved_<日時>"
undo() {
  for f in bot.sqlite3-shm bot.sqlite3-wal bot.sqlite3; do
    if [ -e "$saved/$f" ] && [ -e "data/$f" ]; then echo "data/$f が残っているので止めます"; return 1; fi
  done
  for f in bot.sqlite3-shm bot.sqlite3-wal bot.sqlite3; do
    if [ -e "$saved/$f" ]; then mv "$saved/$f" data/ || return 1; fi
  done
  if [ -e data/RESTORED ]; then mv data/RESTORED "$saved/" || return 1; fi
  [ -s data/bot.sqlite3 ]
}
if undo; then echo "元に戻しました"; else echo "戻せませんでした。何も消さず、起動もしないでください"; fi
```

「元に戻しました」と出たら、`docker compose up -d` で起動します。出なければ、`ls -la data "$saved"` でファイルのある場所を確かめてください。「残っているので止めます」と出て、退避先のデータベースに戻したいときは、`docker compose stop` をしてから、`data/` の `bot.sqlite3`・`bot.sqlite3-wal`・`bot.sqlite3-shm` を新しく作った別のフォルダ（`backups/` の中）へ移し、もう一度流します。`data/restore_new.sqlite3` は控えの写しで、戻した後は要りません。

## 10. 困ったとき

まず `docker compose ps` と `docker compose logs --tail 100` を見ます。終了コードの意味は次のとおりです。

| 終了コード | 意味 | 見る所 |
|---|---|---|
| 1 | 思わぬ失敗 | ログの `traceback`。`PermissionError` なら `data/` の中の持ち主 |
| 2 | 設定の誤り、トークンが無い | §5 の確認のコマンド |
| 3 | 2 つ動いている、フォルダに書けない | `docker compose ps`、`data/` の持ち主と `.env` の `BOT_UID`・`BOT_GID` |
| 4 | データベースを開けない、前の版に戻した | §8・§9 |
| 5 | トークンが違う、Server Members Intent がオフ | §1 の 2・3 |
| 6・7 | Discord につながらない | 回線。自動で起動し直します |

- トークンを変えたときは、`docker compose up -d --force-recreate` で作り直します（`restart` では新しいトークンを読みません）。
- ボタンを押して「インタラクションに失敗しました」と出るときは、Bot が止まっているか、「Interactions Endpoint URL」に何か入っています。
- Bot の記録には秘密を伏せて出しますが、人の ID や書き込みの一部が入ることがあります。記録を人に見せる前に、中身を確かめてください。

## 11. 「自分のデータを消してほしい」と言われたら

運営の命令 `/運営 記録の消去` で、頼んだ人の記録だけを消せます。**元に戻せません。** データベースの行を手で消すことは勧めません（ほかの人の回答まで消えることがあります）。

1. 本人からの依頼かを確かめます（本人のアカウントからの［運営に相談］や DM など）。
2. `/運営 記録の消去` の「利用者」に、本人のメンションか ID を入れます。サーバーを抜けた人も ID で指定できます。確認の画面に、消える件数・残るもの・Discord の投稿へのリンクが出ます。
3. ［消去へ進む］を押し、「消去」と入力して送ります。
4. 要るものは手で消します：リンクの出た募集の初投稿、［運営に相談］の投稿（依頼の投稿そのものを含みます）など。終わった予定のパネルを直せなかったという知らせが運営ログに出たら、そのパネルに名前やアイコンが残っていないかを見て、残っていれば投稿を消します。
5. **依頼の控え（誰の・いつ）を、Bot の外に残してください。** Bot は消した人の ID を残さないので、控えから復元したとき（§9）に、誰を消し直すかはこの控えでしか分かりません。控えは、消す前のバックアップが全部入れ替わったら捨てます。

消し方と、残るもの：

- 日程と出欠の回答、相談のやりとりなどは消します。
- 本人が作った募集は、作成者の名前と補足を外して続きます。募集の題名などは残ります。以後の管理は運営だけができ、作成者宛てのお知らせは運営ログに出ます。
- 操作の記録と AI を使った回数は、名前を外して残ります。
- すぐには消えないもの：毎日のバックアップ（新しい `backup.generations` 回分）、移行の前や手で取った控え、§9 で退避したデータベース、別の機械への写し（自分で消すまで残るものがあります）。ログ（ファイルは 30 日、Docker のログは量で古い分から消えます）。
- Discord の投稿（募集の初投稿、直せなかった終わった予定のパネル、お知らせのメンション、［運営に相談］の投稿、みんなに見える相談への返事、運営ログの知らせ）と、ほかの人が書いた文章に出てくる名前は残ります。AI を使っていた場合、Anthropic 社に送ったものも、この命令では消せません。

うまくいかないとき：

- 「まだ消せません」と出たら、少し待ってやり直します。続くなら `docker compose restart` をしてからやり直します。復元の後でお知らせを止めている間に「通知を送っている途中」と断られたときは、`/運営 通知の再開` のすぐ後にやり直します。
- 本人がまだサーバーにいて募集の対象の役職を持っていれば、次の募集や対象者の編集で、また登録されます。Bot を使えば、記録も新しくできます。
- 控えから復元すると、消した記録も戻ります。お知らせを再開する前に、もう一度消してください（§9 の 5）。

## 12. やめるとき

`docker compose down` で止め、集めたデータが要らなければ `data/`・`backups/` を消します。Discord に投稿されたメッセージは残るので、要らなければ手で消してください。開発者ポータルでアプリを消すと、トークンも使えなくなります。
