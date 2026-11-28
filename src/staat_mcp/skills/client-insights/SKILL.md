---
name: client-insights
description: Find a client the user may see and show that client's insight document (retention pack). Use when the user asks about a client by name, client id or phone number, or asks for a client's retention pack, holdings, highlights or talking points.
---

# Client insights

Two tools, always in this order: `contacts_search`, then `insights_get`.

## 1. Find the client

Call `contacts_search` with what the user gave you. Prefer the most exact criterion:

1. `client_id`, if the user gave one.
2. `last_name`, with `first_name` if known. A trailing `*` matches by prefix (`JAM*`).
3. `phone` (without the area code), with `area_code` if known.
4. `text`, for anything else (e.g. `james gavinski`).

Every criterion you pass must match, so pass only what the user said.

## 2. Make sure it is the right client

- **One match:** go on with its `client_id`.
- **Several matches:** list them for the user (name, date of birth, city, accounts) and ask which
  one they mean. Never pick one yourself: clients often share a name.
- **More matches than returned** (`total` is larger than the list): ask the user for one more
  detail (first name, date of birth, phone), or fetch the next page with `offset`.
- **No match:** say so and ask for another detail.

## 3. Get the insight document

Call `insights_get` with the chosen `client_id` and `format: markdown` (use `text` only when the
user asks for a shorter, plain version). Show the document to the user as returned: do not
summarise or reorder it unless they ask.

## When a tool refuses

Relay the tool's message; it says what the user can do. The usual ones:

- The user has no client split: nobody can fix this in the conversation; an administrator has to
  grant split access.
- No insight document for the client: check the client id with `contacts_search`.
- The user has no GPN on record: insight documents cannot be looked up for them.
