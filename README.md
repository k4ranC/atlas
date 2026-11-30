# Atlas

An always-on voice assistant for **Windows and macOS**, and your phone. Say **"Hey Atlas"** and it
answers out loud, shows the detail on a heads-up display, and can actually do things: read and send
your mail, check every calendar you own, drive the apps on your desktop, move a window to your second
monitor, message on WhatsApp, wake you up, and nudge you before a meeting without being asked.

The brain is **Claude Code running locally against your own Claude subscription**, so there is no API
key and no per-token bill. Listening, transcription and speaker recognition all run on your machine.

![the HUD](docs/hud.png)

---

## What it does

**Voice, hands free.** A wake word listens locally, Whisper transcribes on your GPU, and a neural
voice answers. It knows *who* is speaking, so it can greet your partner by name and stay discreet
when it is not you.

**It reads the screen, not just talks.** Every substantive answer also appears as structured cards:
your next meeting with attendees and location, the weather with an umbrella call, your unread mail
summarised per account. An Event Inspector shows exactly which tools ran, so nothing is a black box.

**It does things.**

| | |
|---|---|
| **Mail** | Gmail, iCloud, and work/school accounts through the Outlook desktop app |
| **Calendars** | every calendar across all accounts at once, with the ones you don't care about filtered out |
| **Desktop** | see the screen, open apps, move windows between monitors, click, type, control media |
| **Messaging** | WhatsApp Desktop, and push notifications to your phone |
| **Time** | reminders, countdown timers, and alarms that keep ringing until you answer |
| **Places** | knows which of your homes you are in as you travel, and follows you for weather |

**It looks after itself.** Tool failures are logged as bugs; a separate engineer process fixes the
code, runs a smoke test, and restarts, with git standing by to revert anything that breaks. A boot
guard rolls back any change that stops it starting, so it cannot brick itself. It also distils
durable lessons from your conversations into long-term memory.

---

## Requirements

- **Windows 10/11** or **macOS** (Apple silicon or Intel)
- An **Anthropic Claude subscription** (Pro or Max) — the assistant runs on your plan
- [uv](https://docs.astral.sh/uv/) · [Node.js](https://nodejs.org) · a microphone
- An NVIDIA GPU is optional on Windows; everywhere else transcription runs on the CPU

**Windows**

```powershell
winget install astral-sh.uv OpenJS.NodeJS.LTS
npm install -g @anthropic-ai/claude-code
```

**macOS** — no Homebrew needed; `uv` has its own installer and Node ships a `.pkg`:

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

Install Node LTS from [nodejs.org](https://nodejs.org), then open a **new** Terminal window and:

```bash
npm install -g @anthropic-ai/claude-code
```

(If you already use Homebrew, `brew install uv node` does the same job.)

### What differs on a Mac

Everything works except **Outlook**, which reads the Windows desktop app through COM and has no
macOS equivalent — put work mail in Gmail or iCloud instead. Two other things to know:

- There is no CUDA, so speech runs on the CPU. `small.en` keeps up on Apple silicon; on an older
  Intel Mac set `speech.whisper_model: base.en` in `config.local.yaml` if replies lag.
- macOS asks permission before any app may watch the screen or drive the keyboard. Grant
  **Microphone**, **Screen Recording** and **Accessibility** to your *terminal* (System Settings →
  Privacy & Security). Without Accessibility, clicking, typing and moving windows fail silently —
  that is the usual cause of "it says it did it but nothing happened".

## Setup

**macOS** — unzip or clone, then:

```bash
cd Atlas
bash scripts/setup.sh
```

**Windows**

```powershell
git clone <your-fork> Atlas
cd Atlas
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1
```

The script asks your name, city, voice and which accounts you want, writes `config.local.yaml`,
installs dependencies, puts a **Atlas** shortcut on your Desktop, and ends by launching `claude`
so you can sign in with the account (Pro/Max) you want Atlas to run on — follow the browser
login and type `/exit` to finish. That's the whole install: one script, start to finish.

**Double-click Atlas** and say *"Hey Atlas"*.

### Starting it

Double-click the Desktop shortcut. It runs hidden with a tray icon (open the HUD, mute the
microphone, mute the voice, quit). Pressing it again just reopens the HUD rather than starting a
second copy. To start it automatically at login:

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\install_autostart.ps1
```

To watch the logs instead, run `.\scripts\run.ps1` in a terminal.

### The desktop app (optional)

`desktop/` is Atlas as an app on the laptop and on the Mac: a tray / menu-bar icon, a floating orb
that shows what Atlas is doing and its live reply (click it to talk, or type), and windows that open
by themselves: a card or group of cards (mail, deadlines, a route, the weather) in its own glass
window, each draft in a focused window with Send, a live list of what Atlas is doing while it
works, and the desk in a window of its own. Pin a window to keep it on top; the rest tidy
themselves away. It is one more screen for the same Atlas: the HUD and the phone keep working
exactly as before.

Build it once per machine (no admin needed; it needs Node.js):

```powershell
cd desktop; npm ci; node build.js --start          # the laptop: Start menu > Atlas
```
```bash
cd desktop && npm ci && node build.js --server https://<laptop>.ts.net --start   # the Mac: ~/Applications/Atlas.app
```

From then on it starts at login (untick *Start at login* in its menu to stop that) and keeps itself
current: a pull that changes its code makes it restart on the new code, and `run.ps1` / `hands.sh`
rebuild it when its Electron version changes. On the Mac, macOS asks for the **microphone** the
first time you click the orb; that is the only permission it needs (the tool server already has
Accessibility and Screen Recording).

- **Ctrl+Alt+Enter** (Mac: **⌘⇧Space**) shows the orb; add Shift (Mac: ⌥) for the desk. Change them
  with `"shortcut"` / `"deskShortcut"` in the app's `settings.json` (`%APPDATA%\Atlas`, or
  `~/Library/Application Support/Atlas`).
- Its tray has the laptop's microphone and voice switches and Quit, so once it is installed you can
  retire Atlas's own tray icon with `desktop: python_tray: false` in `config.local.yaml`.
- On the Mac, close the HUD's browser tab once the app is in use, or both will speak each reply.
- The look: Liquid Glass on macOS 26, Acrylic on Windows 11, light by day and dark at night.

---

## Connecting your accounts

All optional; skip anything you don't want.

**Gmail + Google Calendar.** In the [Google Cloud console](https://console.cloud.google.com), create
a project, enable the **Gmail API** and **Google Calendar API**, add yourself as a test user on the
OAuth consent screen, then create an **OAuth client ID → Desktop app** and save the JSON as
`data\google_credentials.json`. Approve it once:

```powershell
uv run python -m atlas.integrations.google
```

**iCloud** (mail, calendar, Apple Reminders). Generate an app-specific password at
[account.apple.com](https://account.apple.com) → Sign-In and Security, then create `data\secrets.yaml`:

```yaml
icloud:
  apple_id: you@icloud.com
  app_password: xxxx-xxxx-xxxx-xxxx
```

**Work / school Outlook.** Just add the accounts in the classic Outlook desktop app. Atlas reads
them through Outlook itself, so no admin consent is needed and Outlook doesn't need to be open.

**WhatsApp.** Works through WhatsApp Desktop. Add frequent contacts to `data\contacts.yaml`
(`mum: "6591234567"`) so it can open chats directly instead of searching.

**Choosing calendars.** Ask *"list my calendars"*, then filter in `config.local.yaml`:

```yaml
calendars:
  exclude: ["Holidays", "Birthdays", "Public Folders"]
```

---

## Your phone

Atlas runs on your PC; your phone talks to it over [Tailscale](https://tailscale.com), which is free
and needs no port forwarding.

1. Install Tailscale on the PC and the phone, signed into the same account.
2. Enable HTTPS at [the DNS settings](https://login.tailscale.com/admin/dns) (MagicDNS + HTTPS Certificates).
3. On the PC, once: `tailscale serve --bg 8765`. It prints an `https://<machine>.<tailnet>.ts.net` address.
4. Open that on the phone in Safari or Chrome, then **Add to Home Screen**. It runs full screen like an app.
5. Install the **ntfy** app and subscribe to the topic setup generated, so reminders and alarms reach
   you when the page is closed.

> The PC has to be awake for the phone to reach it. Everything that controls your desktop naturally
> requires the machine it controls.

### iPhone Shortcuts

Replace `https://ATLAS` with your Tailscale address.

**"Hey Siri, Atlas"** — a shortcut named `Atlas`:
*Ask for Input* (Text, "Yes?") → *Get Contents of URL* `https://ATLAS/api/ask`, POST, JSON body
`text` = Provided Input, `speak` = false → *Get Dictionary Value* `reply` → *Speak Text*.

**Save this place** — a shortcut named `Atlas: save this place`:
*Get Current Location* → *Ask for Input* (Text, "Name this place") → *Get Contents of URL*
`https://ATLAS/api/location`, POST, JSON body `lat` = Latitude, `lon` = Longitude, `name` = Provided
Input, `kind` = "home".

Run it wherever you are staying, give it a name, and from then on Atlas knows which home you
are in. Weather and "am I home" follow you automatically.

**Look at this** — a shortcut named `Atlas: look at this`, with *Show in Share Sheet* on (Images):
*Convert Image* (to JPEG) → *Get Contents of URL* `https://ATLAS/api/phone-screen`, POST, Request Body
= *File*, the converted image. Take a screenshot, share it to the shortcut, then say "look at this".
Atlas reads the latest one with `see_phone`; it is a still, not a live view.

**Home / away** — Automation → *Leave* or *Arrive* at a location → *Get Contents of URL*
`https://ATLAS/api/presence`, POST, `status` = `"away"` or `"home"`.

Presence decides how you are told things: at your desk it speaks, away it pushes to your phone and
stops reading private mail aloud. Alarms always reach the phone.

---

## Living with it

**Alarms.** *"Wake me up in 30 minutes."* It speaks, pushes urgently to your phone, and keeps ringing
with a louder tone until you say something like *"I'm up"*. Any word stops it. It gives up after ten
minutes so it can never run forever. Say *"snooze"* for five more.

**Proactive.** A morning brief at a time you choose, a spoken heads-up before anything on any
calendar, and reminders you asked for, all without a wake word.

**Two models.** Quick things go to a fast model and heavy multi-step work to a smarter one,
automatically. Say *"use opus"*, *"switch to sonnet"*, or *"auto mode"* to override.

**Voices.** *"Remember my voice, I'm Sam."* Say two or three sentences and it learns. After that it
knows who is talking.

---

## Configuration

`config.yaml` holds the shipped defaults and is safe to commit. **`config.local.yaml` holds
everything about you** — name, city, notification topic, the names it should hear correctly — and is
git-ignored, as is `data/`, which holds tokens, voiceprints, memory and logs.

| Path | What |
|---|---|
| `config.local.yaml` | your settings; overrides `config.yaml` |
| `PERSONA.md` | how Atlas behaves and speaks, with `{{USER}}` filled in at runtime |
| `atlas/brain.py` | drives `claude -p` over stream-json |
| `atlas/ears.py` · `voice.py` | wake word, transcription, speech |
| `atlas/tools_server.py` | the tools Claude can call, over MCP |
| `atlas/selfheal.py` | bug logging, the repair loop, learning |
| `atlas/places.py` · `alarms.py` | where you are, and alarms that persist |
| `ui/` | the HUD |

## Troubleshooting

| Problem | Fix |
|---|---|
| *"I can't reach Claude"* | Run `claude` in a terminal and sign in again |
| Wrong microphone | Set `wake.mic_device` in `config.local.yaml` to part of the device name |
| It cuts you off mid-sentence | Raise `speech.silence_seconds` |
| It mishears a name | Add it to `speech.names`, and to `speech.always_fix` if it persists |
| Nothing on the phone | Check `phone.ntfy_topic` matches the topic in the ntfy app |
| Anything else | `data\atlas.log`, and `http://localhost:8765/api/status` |

---

## Notes

Built as a personal project. It drives a real desktop and real accounts, so read what it can do
before pointing it at anything you care about. Claude Code runs with permissions to act on this
machine; the assistant is blocked from reading `data/secrets.yaml`, and its self-repair is gated
behind a smoke test and git.

Licensed under the [PolyForm Noncommercial License 1.0.0](https://polyformproject.org/licenses/noncommercial/1.0.0).

**Free** to run yourself, study, modify and share — personally, or inside a school, university,
charity or government body. **Not free** for commercial use: you may not sell it, or build a product
or service on it, without a licence from me.

### Commercial licensing

If you want to use Atlas in a business, or build something on top of it, get in touch and we'll
sort out a licence. I'm also available for freelance work.

See `LICENSE` for the full terms.
