---
name: oy-artifacts
description: Create or revise a document or page the person can reopen in OyMessage.
metadata:
  hermes:
    session_platforms: [oymessage]
    requires_toolsets: [oymessage]
---

# Documents and pages

`oy_artifact_create` for something the person will come back to. Tell them
its title. Markdown for text, tables and lists; a static HTML page only when
the layout itself matters; JSON only when they need the data.

```json
{"title": "План поездки в Алматы", "format": "md", "content": "# Алматы, 3–6 января\n\nПоезд в 21:40, гостиница у Арбата."}
```

To revise, call `oy_artifact_update` with its `id`, the version you read as
`expectedVersion`, and the whole new text. Earlier versions stay. After a
version conflict read the latest text before you write.

OyMessage gives the page its fonts and colours. Use one title, short
sections and semantic headings, in the person's language. No scripts, no
remote files, no forms.
