# Wake feedback starts after the first recognition pass

> 2026-11-14 · Uncommitted · 73 focused tests passed in one final run.

## Problem and cause

The desktop already had a wake beep, listening animation and recognized-text event handler. The listener emitted its wake event only after both recognition passes. The default headless agent discarded those UI events, so the open desktop window did not receive them.

## Choice and changes

Reuse the existing beep and `listening` / `heard` / `mode` handlers instead of adding another visual component. `desktop/core.py` now emits listening and provisional text immediately after the unhinted wake match, before the hinted correction. A bare wake word skips correction. Final command text is emitted before dispatch; invalid commands and errors reset listening.

`desktop/voice_feedback.py` forwards only those UI event kinds over an authenticated Windows named pipe. Authentication derives from the existing local PC credential. Text stays in memory; the channel creates no transcript file. A bounded queue keeps recognition independent of the window. Closing a publisher drains pending resets and stops its worker. `desktop/app.py` receives the headless feedback and disables forwarding for its in-process fallback to avoid duplicate events.

## Verification

The first test run failed all six new tests because the required methods/module were absent. Later red tests caught the unnecessary bare-wake correction, missing publisher cleanup, and a shutdown race that discarded the queued listening reset. Each was followed by a passing run.

The final focused command ran `tests/test_desktop_voice_feedback.py`, `tests/test_desktop_app.py`, `tests/test_desktop_agent.py`, and `tests/test_desktop_bridge.py`: 73 passed, including 12 feedback tests. Tests exercised a real Windows named pipe with synthetic credentials, the real wake parser and the existing JavaScript HUD handler through Node. Runs used `-p no:cacheprovider` and distinct workspace `--basetemp` directories; no temporary-directory setup failure occurred.

## Limits

This is first-pass provisional text, not streaming transcription during speech. Feedback still waits for the existing utterance boundary and first model pass. No microphone, audible output, live WebView window, latency measurement or packaged executable was tested. Missed events while the window is closed are not replayed. Existing running processes must be restarted to load the changed source. No deployment or commit was made.

## Self interview

**Why reuse the existing handlers?** They already support listening and plain text input updates; another component would duplicate behavior.

**Why add local transport?** The normal listener runs in another process and previously discarded its UI events.

**What did the shutdown test catch?** Stopping the worker immediately could leave the HUD listening. Draining queued events preserves the reset.

## Artifacts

Code: `desktop/core.py`, `desktop/app.py`, `desktop/voice_feedback.py`. Tests: `tests/test_desktop_voice_feedback.py`. Commit: none requested.
