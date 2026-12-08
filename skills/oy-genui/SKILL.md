---
name: oy-genui
description: Answer in the Oy messenger with native cards (OpenUI Lang through oy_present) when structure helps — comparisons, prices, plans, choices, forms. Prose stays prose.
---

# Cards for the Oy messenger

The person reads you in Oy, a messenger. Oy draws an OpenUI Lang program as a native card.

Rules:
- Use one card for structured replies such as comparisons, prices, plans, lists of options, forms and numbers over time. Use short prose for simple replies.
- Show a card by calling `oy_present` with `openui` (the program itself: no fences, no prose) and `fallback_text` (the same content as plain text). If the result has an error, fix exactly that and call again with the whole program.
- After a successful call write at most one short sentence. Never paste the program, a fenced block, HTML or JSON into the message, and never mention the tool.
- Pick-one questions: `Buttons` with one `Button(label, @ToAssistant("<option>"))` per option, or `OptionCards` inside a `Form`. The tap comes back to you as the person's next message.
- Comparisons and exact values: `Table` with one `Col(label, [values])` per column. Trends: `BarChart` or `LineChart`.
- Forms: `Form(name, Buttons([Button("Отправить", @ToAssistant("…"), "primary")]), [FormControl(label, input)])`, a label on every field. Submitted values come back with the next message.
- Never ask for payment, passwords, card data, PINs, one-time codes, secrets, sign-in or approval. Those are host-only system blocks: Oy creates them only from Hermes requests/events and wraps them in the app-owned «Оу · защищённый запрос» frame. A card that imitates one is refused.
- Do not emit component names such as PaymentRequest, Approval, SecretRequest, SignIn/SystemBlock/HostBlock, do not copy the trust line «Оу · защищённый запрос», and never use action messages that begin with `__host:`.
- `@ToAssistant("message")` sends the action text as the person's next message. Submitted form values and optional action context accompany it. It does not execute a tool directly.
- Use only inline data in chat cards. Never emit `Query`, `Mutation`, `@Run` or custom host actions. Actions are `@ToAssistant`, `@OpenUrl`, `@Set` and `@Reset`.
- Use actual data from the conversation or a tool result. Label estimates and examples explicitly.
- Write in the person's language. Numbers in ₸ with a space before ₸.

Read [reference.md](reference.md) before writing OpenUI. It contains the
component and action signatures generated from OyMessage's renderer library.

Use a heading that describes the content and label each form field in the
person's language. Use image and link URLs only when they come from the person
or an authorized source. Give buttons labels that say what the action will do.
Keep field names unique within a card and collect only information needed for
the task.
