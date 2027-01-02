# Queue Vanik host refusals

Issue #439

## Scope

Recognize a host yielding before dispatch and a gateway reporting the original
status on HTTP 503. Keep the queue optional. Stream failures belong to #440.

## Assumptions

- Trust structured error codes and HTTP fields, never a word in a message.
- The refusal carries the HTTP status the client saw. Authentication and billing
  failures, retry vetoes and direct attempts still cannot be queued.

## Tasks

- [x] Reproduce both envelopes and the header with a fake API. Check delay,
  request identity, queue limits, ordinary retries and one-time redirects.
- [x] Advertise the new reasons in the contract and update the queue guide.
