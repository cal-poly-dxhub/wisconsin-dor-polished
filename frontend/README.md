# Frontend

The Next.js (App Router) web client. It signs users in with Cognito, sends questions over
the HTTP API, and renders the answer streamed over the WebSocket API: the text, source
cards, clarification choices and the agent trace. The CDK stack builds and hosts it on
CloudFront (`infra/stacks/webapp-stack.ts`).

To run it locally against a deployed backend, see
[Local development](../README.md#local-development) in the repository README.

## Layout

| Path | Contents |
| --- | --- |
| `src/app/` | Routes: the chat page, `/login`, `/signup`, `/forgot-password`, `/auth/callback`, `/admin/*` |
| `src/components/` | Chat UI, message rendering, source cards, the agent-trace panel |
| `src/hooks/` | `use-validated-websocket.ts` (socket and frame validation), `use-websocket-chat.ts` (message routing), activity data |
| `src/stores/` | Zustand stores for chat, feedback and settings |
| `src/contexts/` | `auth-context.tsx` (Cognito session, `hasAdminGroup`) |
| `src/api/`, `src/lib/` | HTTP client, auth helpers, link and citation resolution |
| `types/message-types.ts` | Zod schemas for every WebSocket message |

## Admin pages

`/admin/activity` (questions, answers and feedback), `/admin/chunks` (a document's chunks
before embedding), `/admin/canvas` (one retrieval run, visualized) and `/admin/ingest`
(ingest a document by URL). They require membership in the `Admins` Cognito group, which
the API also enforces on every `/admin/*` route; see [security](../docs/security.md).

## WebSocket messages

Every frame is validated against the Zod union in `types/message-types.ts`, and a frame
that does not match is dropped. Changing a message means changing the backend model, the
Zod schema and the handler together; the checklist is in
[architecture](../docs/architecture.md#websocket-contract).

## Tests and lint

```bash
bun run test        # tests live in test/ directories next to the code they cover
bun run lint
```
