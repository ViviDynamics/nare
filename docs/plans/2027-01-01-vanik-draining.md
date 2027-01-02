# Handle a Vanik host draining during a stream

Issue #440

## Scope

Recognize a drain signalled by the event name or the chunk code. Use the
existing dropped-stream policy. HTTP capacity refusals belong to #439.

## Assumptions

- A drain ends the response even if a later chunk looks successful.
- A retry must respect prior visible output, retry vetoes, usage accounting,
  the existing request budget and the one-time redirect rule.

## Tasks

- [x] Reproduce both signals before and after output and discard incomplete
  answers and tool calls. Check retry limits and direct requests.
- [ ] Document when a draining host can trigger a new request.
