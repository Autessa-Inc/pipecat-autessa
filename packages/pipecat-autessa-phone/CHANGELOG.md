# Changelog

All notable changes to this package are listed here. This project uses semantic versioning.

## 0.5.0 (unreleased)

- Needs `autessa-phone` 0.5, so it can be installed together with the firewall package.

## 0.2.1

- No code changes. Released together with the other packages in this repo.

## 0.2.0 (2026-12-16)

- Needs `autessa-phone` 0.2. No other changes.

## 0.1.1

- No code changes. Released together with the other packages in this repo.

## 0.1.0

Initial release.

- `AutessaPhoneTransport`, `AutessaFrameSerializer` and `read_start()`: answer an Autessa phone number with a Pipecat bot (mu-law 8 kHz audio, keypad presses, interruptions, hang-up).
- `transfer_frame()`, `mark_frame()` and `hangup_frame()` to control the call.
- A refused transfer (`TRANSFER_NOT_ALLOWED`) becomes an `AutessaPhoneErrorFrame` and calls `on_error`; the call stays open.
- Needs Pipecat 1.15 or later (`pipecat-ai>=1.15,<2`); tested with v1.15.0 and v1.16.0.
