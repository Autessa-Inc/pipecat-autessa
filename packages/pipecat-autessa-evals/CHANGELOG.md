# Changelog

All notable changes to this package are listed here. This project uses semantic versioning.

## 0.5.0 (unreleased)

- Needs `autessa-evals` 0.5, so it can be installed together with the firewall package.

## 0.2.1

- No code changes. Released together with the other packages in this repo.

## 0.2.0 (2026-12-16)

- Needs `autessa-evals` 0.2. No other changes.

## 0.1.1

- No code changes. Released together with the other packages in this repo.

## 0.1.0

Initial release.

- `AutessaCallGrader`: collects the call's transcript and grades it with Autessa evals when the call ends (`on_result`, the `on_grade_result` event and `AutessaCallGrade`).
- `grade_transcript()` for transcripts gathered elsewhere.
- Needs Pipecat 1.15 or later (`pipecat-ai>=1.15,<2`); tested with v1.15.0 and v1.16.0.
