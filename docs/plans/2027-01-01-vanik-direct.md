# One-time redirects for Vanik chat completions

Issue #432

## Scope

Follow one HTTP 307 for Vanik and Vanik staging. Keep the existing stream
parser, request accounting and model discovery. Host draining and capacity
signals have separate retry semantics and are outside this change.

## Assumptions

- The API may route a chat to a serving host when the client opts in.
  A fallback asks the API to serve the request itself.
- The redirect URL is a credential. Neither provider errors nor HTTP logs
  may expose it. The serving host needs only the exact original body.
- Only a failure to establish a connection permits one fallback. The run
  deadline and cancellation still apply.

## Tasks

- [x] Test the one-hop wire contract, address validation, direct failures
  and connection fallback using a fake transport.
- [ ] Support private CA trust for the serving host and verify it on loopback.
- [ ] Check the event stream, saved session and HTTP logs for ticket exposure.
  Document the routing rules and CA setting.
