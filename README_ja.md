<p align="center"><img src="assets/branding/product_hypothesis_wordmark.png" alt="Product Hypothesis software engineering" width="320"></p>

# PH_chat_support_bot

[English](README.md) | 日本語

Discord での集まりの募集や日程調整、メンバーのサポートをお手伝いする Bot です。Discord に慣れていない人でも、できるだけボタンを押すだけで使えるように作っています。

作っているのは Product Hypothesis software engineering です。Discord 社の製品ではなく、Discord 社の承認や支援は受けていません。

**画面の文は日本語だけです。** 招待リンクは配っていません。使いたい人が、自分の Discord アプリを作り、自分の機械で動かします。1 つの Bot で扱えるのは 1 つのサーバーだけです。

## できること

- **参加先の案内**：活動（ゲームや集まり）ごとのチャンネルと、受付中の募集を案内します。
- **募集と日程調整**：フォーラムに募集を作り、候補日への回答（5 段階）を集め、開催日を決めて出欠を取ります。お知らせ（リマインド）も送ります。
- **使い方の質問**：同梱の Discord の手引きと、自分で書いた手引きから答えを探します。
- **運営に相談**：困りごとを、運営向けに決めたチャンネルに届けます。だれが見られるかは、動かす人がチャンネルの権限で決めます。Bot が送信を止めるのは、`@everyone` に見える設定のときと、確かめられないときだけです。
- **AI（任意・有料）**：Claude の API キーを用意すると、質問への回答と、会話での募集作りができます。AI が無くても、ほかの機能は使えます。

Bot は、画面の文の中で自分を「サポートAI」と呼びます。AI を切っていても同じです。これは Discord のアプリに付ける名前とは別で、設定では変えられません。

## 要るもの

- Docker と `docker compose`（V2）が使える、いつも動いている機械。確かめたのは Linux（x86-64）の NAS です。Windows・Mac の Docker Desktop と、ARM の機械では確かめていません。
- Discord のサーバーを管理する権限と、自分で作る Discord アプリ（無料）。
- AI を使う場合だけ：Anthropic の API キー（有料）。費用の目安は [docs/ai.md](docs/ai.md) にあります。

外からの接続を受けないので、ポートの開放や固定 IP は要りません。

## はじめ方

くわしい手順は [docs/setup.md](docs/setup.md) にあります。流れだけ書くと次のとおりです。

1. Discord の開発者ポータルでアプリを作り、サーバーに招待します。
2. このリポジトリを取ってきて、`config/settings.starter.yaml` を `config/settings.yaml` に写し、サーバーとチャンネルの ID を書きます。トークンは `secrets/bot.env` に書きます。
3. 設定を確かめます：`docker compose run --rm bot python -m app.check_settings`
4. 起動します：`docker compose up -d`

起動の前に、フォルダの用意と `.env` への記入も要ります（しないと、書き込めずに止まります）。初めての方は、[docs/setup.md](docs/setup.md) の順に進めてください。

| 文書 | 中身 |
|---|---|
| [docs/setup.md](docs/setup.md) | 導入・更新・バックアップ・困ったとき |
| [docs/ai.md](docs/ai.md) | AI を使うときの設定・費用・送る中身・注意 |
| [docs/privacy_template.md](docs/privacy_template.md) | プライバシーポリシーのひな型 |

## 動かす人の責任

- Discord のアプリの持ち主は、動かすあなたです。[Discord の開発者向けの規約とポリシー](https://support-dev.discord.com/hc/en-us/articles/8562894815383-Discord-Developer-Terms-of-Service)に従い、**プライバシーポリシーをご自身で用意してください。**
- Bot が集めたデータは、あなたの機械の `data/` と `backups/` に保存され、この Bot の開発者には届きません。ただし Discord を通ってやりとりされ、AI を使う場合は Anthropic 社にも送られます。
- 保存するデータを Bot は暗号化しません。守り方は [docs/setup.md](docs/setup.md) にあります。
- 相談の届け先のチャンネルは、運営だけが見られるようにしてください。
- トークンと API キーは、ほかの人に渡したり、公開の場所に貼ったりしないでください。
- この文書は、法律の助言ではありません。

## 作り方について

このソフトは、生成 AI の力を借りて開発しています。現状のまま提供するもので、正しさや安全は保証しません。大事な場で使う前に、試験用のサーバーで試してください。

これは、Bot の AI の機能（任意）とは別の話です。

## ご意見・不具合の報告

ご意見・ご要望・不具合の報告は歓迎です。気軽に知らせていただけるとうれしいです。ただ、個人が空いた時間に作っているので、お返事や対応はお約束できません。

Issue などの公開の場には、個人情報・トークン・API キー・相談の中身を書かないでください。安全にかかわる弱点を見つけたときは、[SECURITY.md](SECURITY.md) をご覧ください。

## このリポジトリに入っているもの

- 動かすのに要るものだけです。自動の試験と開発の道具は入っていません。
- コードのコメントにある「仕様 09 §…」や「CH-…」は、公開していない設計の記録を指しています。

## ライセンス

- ソースコードと文書：[MIT](LICENSE)
- ロゴ・ワードマーク・Bot のアイコン：MIT には**含まれません**。[assets/LICENSE.md](assets/LICENSE.md) をご覧ください。
- ビルドのときに取ってくるライブラリ：[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)
