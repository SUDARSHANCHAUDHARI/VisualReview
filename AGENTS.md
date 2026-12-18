# VisualReview

Shared agent instructions. Claude Code and Codex both read this file natively.

Stack: **Python 3 stdlib + one HTML page**. Test command: `python3 -m unittest discover -s tests`.

## Shape

- `visual_review.py`: CLI with `capture` (headless Chrome screenshots) and `serve` (annotator
  server on 127.0.0.1 that writes `feedback.json` and exits on Done).
- `annotator.html`: the annotator UI, vanilla JS, no build step.
- `skill/visual-review/SKILL.md`: the agent loop that drives the CLI.
- `tests/`: unit tests for the pure helpers and one in-process server round trip.

No third-party Python packages and no npm. Keep it that way unless there is a stated reason.

## Non-negotiable

**Verify before claiming.** Read the actual source before stating that something exists,
changed, passed, failed or was removed. If it is not verified, say so and ask.

**Smallest change that solves the problem.** No speculative features, no abstraction for
single-use code. Every changed line traces to the request.

**Stage explicitly.** Never `git add .` or `git add -A`. Feature branches only; never commit
directly to `main` or `master`. Never commit `.env`, credentials or signing material.

**Scope.** Agree scope first, then work independently to completion. If out-of-scope work is
required to finish, stop and say so rather than doing it.
