# HiddenInk

Everything hidden in a file, on purpose or by accident, found before you share it with AI or anyone else, plus the carbon of your AI use. Works in the Claude app with no coding.

Every check ends with **carbon used vs saved**: the estimated CO2 of the check itself, and how much you save by sharing the cleaned or trimmed copy instead of the full original.

| Command | What it does |
|---|---|
| /preflight | One red, amber or green verdict for privacy, hidden tricks and carbon, plus a cleaned safe copy |
| /privacy | Finds passwords, access keys, card and bank numbers, National Insurance and passport numbers, emails, phones and dates of birth, and redacts them |
| /safety | Reveals instructions hidden for AI (invisible Unicode text; white, tiny, same-as-background or hidden text in Word files and web pages; academic AI traps; encoded text), data-leak image links, disguised web addresses, look-alike letters and harmful commands |
| /cv | Checks a CV or resume for hidden text aimed at AI screening, personal data it does not need, and leftover edits; for recruiters and job seekers |
| /scam | Checks an email or message for scam and phishing signs: fake senders, look-alike links, pressure, money or password requests, odd attachments, QR codes |
| /footprint | Carbon used vs saved for a document, a task or the current chat, in everyday terms, with a running total and tips that cut it |

You can also just ask, for example "is this safe to paste into an AI chat?" with a file attached.

## Screenshots

Attach a screenshot or photo to /preflight, /privacy or /safety. HiddenInk lists personal details you might not notice (notifications, tabs, addresses, card numbers, other people's messages) and faint hidden text, and tells you what to crop before sharing.

## Office files

/preflight and /privacy also find what files carry by accident: tracked changes (including deleted text), comments, author and company names, hidden Excel sheets, rows and columns, and PowerPoint speaker notes and hidden slides.

## How it works

The plugin is a set of instructions (a skill) that Claude follows to inspect your content. It adds no extra programs, no outside services and no extra AI calls beyond the chat you are already having.

## Limits

- Rule-based checks catch common formats, not everything. GREEN means nothing was found, not a guarantee. Names and free-text personal details are not reliably detected. Hidden data stored inside image files (such as photo location) cannot be seen. The scam check cannot see email headers, so it can only judge what is in the message.
- Carbon figures are estimates from published research (Epoch AI for energy per token, Ember for grid intensity). No AI provider publishes exact per-request energy figures.

## About

Part of the AgentForge project by namitzz. The full AgentForge plugin, with an offline checker script and guardrails for Claude Code, lives in the root of this repository. Free for personal, educational and other non-commercial use under the PolyForm Noncommercial License 1.0.0. For commercial use, contact the author.
