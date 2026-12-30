# Changelog

All notable changes to this package are listed here. This project uses semantic versioning.

## 0.5.0 (unreleased)

- Needs `autessa-redact` 0.5, so it can be installed together with the firewall package.

## 0.2.1

- When an upload fails during a call, or a call ends without an `EndFrame` or `CancelFrame`, `AutessaRedactionProcessor` deletes the temporary audio file. Needs `autessa-redact` later than 0.2.0; with 0.2.0 the file stays open until the processor is gone.

## 0.2.0 (2026-12-16)

- Needs `autessa-redact` 0.2. No other changes.

## 0.1.1 (2026-12-17)

- `AutessaRedactionProcessor` takes `redact_options`, which passes any other redaction option, such as `payment_segment`, `keep` or `tuning`. Needs `autessa-redact` 0.1.1 or later.

## 0.1.0

Initial release.

- `AutessaRedactionProcessor`: records the caller and the bot on two channels, uploads the audio in chunks during the call, and redacts the full recording with Autessa SecurePass when the call ends.
- Finalize sends per-channel chunk counts; chunks reported missing are sent again once from a temporary spool file.
- `AutessaRedactionResult`, `on_result` and the `on_redaction_result` event; `wait`, `timeout`, `webhook_url` and `fetch_transcript` options.
- Needs Pipecat 1.15 or later (`pipecat-ai>=1.15,<2`); tested with v1.15.0 and v1.16.0.
