# tiktok-live-pipeline

A self-hosted pipeline on macOS. It sends a Telegram alert when chosen TikTok creators go live, records their streams, and adds Chinese subtitles to the Arabic recordings, without needing the operator present.

> Built for one real need: TikTok's own go-live notifications were unreliable. The operator also follows Arabic-speaking (Gulf dialect) streams as a Chinese speaker learning Arabic, and wanted to rewatch missed streams with subtitles.

---

## What it does

1. **Alerts:** checks a list of creators every 60 s and sends a Telegram message as soon as one goes live.
2. **Remote control:** the list is managed by sending commands to the Telegram bot (`/add`, `/del`, `/rec` …), so no files need editing and no restart is needed.
3. **Recording:** records selected creators automatically. A recording survives dropped or frozen connections, and the pieces are merged into one clean MP4.
4. **Subtitles:** each finished recording is transcribed (Arabic), translated (Chinese) and subtitled on the Mac itself. The Telegram bot reports when the video is ready.

```mermaid
flowchart LR
    A[TikTok live rooms] -->|poll every 60 s| B(Notifier)
    B -->|go-live alert| T[Telegram bot]
    T -->|/add /del /rec /sub| B
    B -->|yt-dlp + ffmpeg<br/>stall watchdog, auto-resume| C[Recording parts]
    C -->|normalise video<br/>fill audio gaps<br/>concatenate| D[One MP4]
    D -->|persistent job queue| E[Subtitle pipeline]
    E --> F[Arabic speech recognition<br/>mlx-whisper large-v3]
    F --> G[Sentence segmentation]
    G --> H[Context-aware translation<br/>local LLM via Ollama]
    H --> I[ASS subtitles<br/>Chinese + romanised Arabic]
    I --> J[Video with burned-in subtitles]
    J -->|done| T
```

---

## Engineering highlights

| Problem | What was done |
|---|---|
| **Missed or duplicate alerts** | Offline status needs 3 consecutive checks (debounce). Creators who are live when the notifier restarts get a new alert. Alerts are retried until delivered. Messages are sent as plain text, because Markdown mode broke on usernames containing `_`. |
| **Recordings cut short or frozen** | A watchdog restarts the current part if the file grows by less than 32 KB in 60 s. While the creator is still live, a new part starts 3 s after a drop. Parts left over from a crash are recovered at startup. Recording does not start when disk space is low. |
| **"Cannot Decode" on export** | Streams change resolution mid-broadcast (for example 720×1280 → 360×654). Each part is re-encoded to a fixed frame size, constant frame rate and 48 kHz AAC before concatenation. |
| **Subtitles drifting ~14 s out of sync** | Root cause: live AAC audio drops packets. Decoders that close up the gaps turned a 506.3 s stream into 492.7 s of audio, so every timestamp after a gap was early. Fixed with `aresample=async=1:first_pts=0`, which fills the gaps with silence, both when merging and before speech recognition. Verified by comparing word timestamps with voice-activity detection. |
| **Translation errors** | Before translating, the model summarises each scene in one line. Each batch is translated with 6 lines of context before and 3 after. The model repeats each line's first Arabic word, so a line paired with the wrong translation is caught and translated again on its own. Dialect glossary and name tables are included only when those words appear. Automatic checks re-translate lines where insults were softened or where vague verbs (e.g. 搞) gave the wrong meaning. |
| **Crashes during long jobs** | Subtitle jobs are saved to a JSON queue and resume after a restart. Child processes are stopped cleanly on shutdown. |
| **macOS background service** | A `launchd` agent failed with exit code 78 because macOS privacy controls (TCC) block access to `~/Downloads`. It was replaced by a Login Item. `caffeinate` keeps the Mac awake while recording. |

**Privacy:** speech recognition and translation run on the Mac. Nothing goes to cloud AI services; only Telegram messages leave the machine. The bot token lives in `.env`, which is never committed. The bot only accepts commands from the configured chat ID.

---

## Tech stack

- **Python 3 (asyncio):** the notifier, using [TikTokLive](https://github.com/isaackogan/TikTokLive) for live status and `httpx` for the Telegram Bot API.
- **yt-dlp + ffmpeg** (`imageio-ffmpeg`): recording, normalising and concatenating.
- **mlx-whisper** (Whisper large-v3 on Apple Silicon): Arabic speech recognition with word timestamps.
- **Ollama** with a local model (default `gemma4:12b`): translation and romanisation.
- **ASS subtitles + ffmpeg/libass:** burned-in subtitles. Each line shows romanised Arabic above the Chinese translation.
- **Bash + AppleScript:** the drag-and-drop subtitle app and the launchers.

---

## Repository layout

```
notifier/
  tiktok_live_notifier.py   alerts, Telegram commands, recording, subtitle queue
  start-notifier.command    launcher (reads .env); add to Login Items
  .env.example              Telegram bot token + chat ID
  requirements.txt
subtitles/
  run.sh                    pipeline entry: listen -> segment -> translate -> romanise -> burn in
  listen.py                 Whisper pass + second pass over gaps that sound silent but are not
  segment.py                rebuilds sentences from word timestamps
  translate_srt.py          context-aware translation with checks that each line still matches its translation
  romanise.py               Latin-letter pronunciation for each Arabic line
  make_ass.py               subtitle layout and pacing
  tail.py                   reuses earlier work when a recording grows
  precise.py                three independent recognition passes for manual checking
  dialect.txt names.txt phrases.txt swears.txt   glossaries (editable)
  install.sh app.applescript                     builds the drag-and-drop app
```

The bot replies and the subtitle app's interface are in Chinese, because the tool was built for a Chinese-speaking user.

---

## Setup (macOS, Apple Silicon)

**1. Telegram bot**
- Create a bot with [@BotFather](https://t.me/BotFather) and copy the token.
- Send the bot any message, then open `https://api.telegram.org/bot<TOKEN>/getUpdates` to find your chat ID.

**2. Notifier**
```bash
cd notifier
python3 -m venv tt-venv
./tt-venv/bin/pip install -r requirements.txt
cp .env.example .env          # fill in TG_BOT_TOKEN and TG_CHAT_ID
chmod +x start-notifier.command
./start-notifier.command
```
To start it at login, add `start-notifier.command` under *System Settings → General → Login Items*. Then send `/add <username>` to the bot.

**3. Subtitles (optional)**
```bash
brew install ollama
ollama pull gemma4:12b        # or another model; set SUB_MODEL to change it
pip3 install -r subtitles/requirements.txt
bash subtitles/install.sh     # installs ffmpeg-full if needed and builds the drag-and-drop app
```
Put a CJK font in `subtitles/fonts/` (see the README there). Recordings are subtitled automatically. Any other video can be dropped onto the app.

---

## Telegram commands

| Command | Effect |
|---|---|
| `/add user` · `/del user` · `/list` | manage the watch list (`+user` / `-user` and profile links also work; several names per message are fine) |
| `/rec user` · `/norec user` | turn automatic recording on or off for a creator |
| `/sub` | show subtitle queue progress |
| `/nosub user` · `/sub user` | skip subtitles for a creator / turn them back on |

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `TG_BOT_TOKEN`, `TG_CHAT_ID` | (none) | Telegram bot and the only chat allowed to send commands |
| `TT_POLL_INTERVAL` | `60` | seconds between checks |
| `TT_OFFLINE_CONFIRM` | `3` | consecutive "offline" checks before a creator counts as offline |
| `SUBTITLE_RUN` | auto | path to `subtitles/run.sh` if it is not found automatically |
| `SUBTITLE_HINT` | generic | one-line description of the stream, passed to the translator |
| `SUB_MODEL` | `gemma4:12b` | Ollama model used for translation |

---

## Limitations

- The subtitle pipeline needs Apple Silicon (MLX). The notifier runs anywhere Python runs.
- TikTok changes can break live detection or recording until the libraries are updated.
- Speech recognition of Gulf dialect in noisy streams is imperfect, and translations can be wrong. Use the subtitles as a viewing aid, not as a transcript.

## Responsible use

For personal viewing only. Respect creators and TikTok's Terms of Service, and do not redistribute recordings.

## About this project

Designed, tested and run day to day by me, on real streams on my own Mac. I wrote the code with an AI coding assistant (Claude). Debugging the live-stream problems above was done together, using logs and measurements from real recordings.

## Licence

MIT, see [LICENSE](LICENSE).
