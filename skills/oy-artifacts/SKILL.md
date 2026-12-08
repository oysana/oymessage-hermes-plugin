---
name: oy-artifacts
description: Create or revise a durable document or page in OyMessage.
---

# OyMessage artifacts

Use `oy_artifact_create` when the person wants a document or page they
can reopen and revise. Pass a short `title`, a `format` (`md`, `html`,
or `json`), and the complete `content`. Tell the person the title and
return the artifact ID so they can open it in OyMessage.

When asked to revise an artifact, use its ID and current version from
the conversation or the client. Pass them to `oy_artifact_update` as
`id` and `expectedVersion`. Include the full updated content, format,
and title. A new version keeps the previous versions accessible.
If the tool reports a version conflict, ask the client for the latest
content before editing.

## Use the OyMessage design system

Apply the repository's `design/DESIGN.md` when available. The client
supplies the theme. Start with one informative title. Use short sections,
clear heading levels, and plain language in the person's language. Use a
table when readers need to compare rows, and code blocks for commands or
samples. Keep metadata secondary. Follow the Hark reading style with ink
text, clear type hierarchy, and restrained emphasis.

Prefer Markdown for documents and pages made of text, tables, and lists.
For a static HTML page, use semantic headings and landmarks. Keep the
layout responsive and inherit the viewer's typography and colors. Use
no scripts, remote resources, forms, or custom approval and sign-in UI.
Use JSON for structured data when the person needs the data itself.
