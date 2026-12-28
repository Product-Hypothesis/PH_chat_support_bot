# 安全にかかわる弱点の知らせ方 / Security Policy

## 日本語

安全にかかわる弱点を見つけたときは、**公開の Issue には書かず**、GitHub の非公開の報告（private vulnerability reporting）を使ってください。このリポジトリの「Security」の画面の「Report a vulnerability」から送れます。

「Report a vulnerability」が表示されないときは、弱点の中身は書かずに、非公開の窓口が使えないことだけを Issue で知らせてください。

- 何が起きるか、どうすると起きるか、使っている版（コミット）を書いていただけると助かります。
- 本物のトークン・API キー・他の人の個人情報や相談の中身は、書かないでください。
- トークンや API キーが漏れたかもしれないときは、報告より先に、開発者ポータルや Anthropic のコンソールで無効にして作り直してください。

個人が空いた時間に作っているので、返事や直す期限はお約束できません。それでも、知らせていただけるとうれしいです。

### 対応するバージョン

原則として、最新の公開版を対象に確認します。古い版への修正はお約束できません。

## English

If you find a security problem, please **do not open a public issue**. Use GitHub's private vulnerability reporting: open the "Security" tab of this repository and choose "Report a vulnerability".

If "Report a vulnerability" is not available, please open an issue only to say that the private reporting channel is unavailable. Do not include any details of the problem.

- It helps to say what happens, how to reproduce it, and which version (commit) you use.
- Do not include real tokens, API keys, or other people's personal information or private support conversations.
- If a token or API key may have leaked, revoke it first (in the Discord developer portal or the Anthropic console), then report.

I work on this project in my spare time, so I cannot promise when I will reply or fix a problem. I am still glad to hear from you.

### Supported versions

Reports are generally reviewed against the latest public version. Fixes for older versions are not guaranteed.
