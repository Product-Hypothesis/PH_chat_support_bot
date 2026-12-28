<p align="center"><img src="assets/branding/product_hypothesis_wordmark.png" alt="Product Hypothesis software engineering" width="320"></p>

# PH_chat_support_bot

English | [日本語](README_ja.md)

**A self-hosted Discord bot for organizing events, coordinating schedules, and helping community members.**

PH_chat_support_bot makes it easier to plan activities, collect availability, and help people who are new to Discord. Most features need only a few button clicks.

Developed by Product Hypothesis software engineering. This project is independent and is not affiliated with, endorsed by, or sponsored by Discord Inc.

**The bot's screens and messages are in Japanese only.** The detailed documents are also in Japanese only. There is no invite link: you create your own Discord application and run the bot on your own machine. One running bot serves exactly one server.

## What it does

- **Finding where to join:** shows the channels and the events open for sign-up for each activity (a game, a club, and so on).
- **Events and scheduling:** posts events in a forum, collects availability for the proposed dates (five levels), lets the organizer choose the final date and take attendance, and sends reminders.
- **Guides and help:** searches the bundled Discord guide and the guides you write.
- **Contacting moderators:** delivers a request for help to the channel you set up for your moderators. You decide who can see that channel through its permissions. The bot refuses to send only when the channel is visible to `@everyone` or when it cannot check this.
- **AI (optional, paid):** with a Claude API key, the bot can answer questions and create events through conversation. Everything else works without AI.

In its messages the bot calls itself "サポートAI" ("Support AI"), even when AI is turned off. This is separate from the name you give your Discord application, and it cannot be changed in the settings.

## What you need

- A machine that is always on and has Docker with `docker compose` (V2). It has been checked on a Linux (x86-64) NAS. Docker Desktop on Windows or macOS, and ARM machines, have not been checked.
- Permission to manage your Discord server, and your own Discord application (free).
- Only if you use AI: an Anthropic API key (paid). See [docs/ai.md](docs/ai.md) for cost estimates.

The bot does not accept incoming connections, so you do not need to open ports or have a fixed IP address.

## Getting started

The full steps are in [docs/setup.md](docs/setup.md). In short:

1. Create an application in the Discord developer portal and invite it to your server.
2. Get this repository, copy `config/settings.starter.yaml` to `config/settings.yaml`, and fill in your server and channel IDs. Put the token in `secrets/bot.env`.
3. Check the settings: `docker compose run --rm bot python -m app.check_settings`
4. Start: `docker compose up -d`

You also need to create some folders and a `.env` file first, or the bot will stop because it cannot write. If this is your first time, please follow [docs/setup.md](docs/setup.md) in order.

| Document (Japanese) | Contents |
|---|---|
| [docs/setup.md](docs/setup.md) | Installing, updating, backups, troubleshooting |
| [docs/ai.md](docs/ai.md) | AI settings, cost, what is sent, cautions |
| [docs/privacy_template.md](docs/privacy_template.md) | A privacy policy template |

## Your responsibility as the operator

- You own the Discord application. Follow [Discord's developer terms and policies](https://support-dev.discord.com/hc/en-us/articles/8562894815383-Discord-Developer-Terms-of-Service), and **prepare your own privacy policy**.
- The data the bot collects is stored in `data/` and `backups/` on your machine and is not sent to the developer of this bot. It also passes through Discord, and, if you use AI, parts of it are sent to Anthropic.
- The bot does not encrypt the stored data. See [docs/setup.md](docs/setup.md) for how to protect it.
- Make sure that only your moderators can see the channel that receives help requests.
- Never give your token or API key to others or paste them anywhere public.
- Nothing here is legal advice.

## AI-assisted development

This project is developed with the assistance of generative AI, including coding, testing, code review, and documentation. The software is provided as is, without any guarantee of correctness or security. Please try it on a test server before relying on it in your community.

This is separate from the bot's own AI features, which are optional.

## Feedback and support

Feedback, suggestions, and bug reports are always welcome! I work on this project in my spare time, so I may not be able to reply to every message or act on every suggestion. Thank you for taking the time to share your thoughts.

Please keep personal information, tokens, API keys, and private support conversations out of public issues. To report a security problem, see [SECURITY.md](SECURITY.md).

## What is in this repository

- Only what is needed to run the bot. Automated tests and development tools are not included.
- Code comments such as "仕様 09 §…" or "CH-…" refer to design records that are not published.

## License

- Source code and documents: [MIT](LICENSE)
- Logo, wordmark and bot icon: **not** covered by MIT. See [assets/LICENSE.md](assets/LICENSE.md).
- Libraries installed when you build: [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)
