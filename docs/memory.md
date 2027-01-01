# Memory

Torva keeps a small household memory in SQLite (`data/memory.db`, override with `TORVA_MEMORY_DB`). The store lives in
`server/memory.py`; the voice flows, privacy rules and caps live in `server/tools/memory.py`. The fast router
(`server/router.py`, clause 0b of `try_route`) turns the phrases below into `memory` tool calls, so they are deterministic
and never wait for the LLM.

## Phrases

| Say | Result |
| --- | --- |
| "remember that my wife's name is Sam" | saved as key `wife's name`, value `Sam` |
| "remember I'm allergic to peanuts" | saved as a note: "you are allergic to peanuts" |
| "what do you remember" / "what do you know about me" | spoken summary (6 items, then "and N more") plus a card |
| "what do you remember about peanuts" | the same, filtered |
| "what's my wife's name" | answered from the store; "I don't know your wife's name yet." when absent |
| "forget that" | drops the last remembered item and says what it was |
| "don't remember that" | undoes the last save (restores the old value if it was an update, within 10 minutes) |
| "forget everything about peanuts", "forget my wife's name" | drops every matching entry and says so |
| "forget all of it" / "forget everything" | asks "Are you sure?"; only a "yes" within 30 seconds on the same device wipes |

Not triggers: "remember when we went to the lake", "I remember that song", "remember to buy milk" (a reminder),
"forget it", "never mind", "make a note that ..." (reminders and the planner). "What's my next alarm" and other
"what's my ..." questions go to the planner unless the fact is stored or clearly personal (family, pets, birthdays,
favourites).

## Entries

Each fact has a key (the subject), a value, a category (`personal` for "my ...", `fact`, `note`, or whatever the LLM tool
passes), created and updated times and the source device. Restating a key updates it in place ("Okay, I updated your
wife's name from Sam to Anna."); the same value again says "I already knew that."

Caps: 100 facts (`MAX_FACTS`; updating an existing key still works when full), keys up to 80 characters, spoken values up
to 200 (`MAX_VOICE_CHARS`) and 500 through the tool (`server/memory.py`).

The `source` column is added to the table on first write (`ALTER TABLE`), so existing stores keep working.

## Privacy

Anything that looks like a secret is refused and never written, by voice or through the LLM tool: passwords, passcodes,
PINs, API keys, tokens, door/garage/alarm codes, card numbers (13 to 19 digits), well-known key prefixes and long random
tokens. The reply is "I won't store passwords or keys; use a password manager."

Recall answers come only from the store. There is no guest or lock-screen context in the codebase yet, so nothing
gates speaking stored facts; add that check in `server/tools/memory.py` when such a flag exists.

## Failure handling

A store that is not a valid SQLite file is moved aside to `memory.corrupt-<unix time>.db` next to it, a fresh store is
started, and the next reply starts with "My memory file was damaged, so I moved it aside and started fresh." Any other
error in the tool becomes "I could not reach my memory just now."; a memory problem never crashes a turn.

## Planner prompt

`server/llm.py` appends `server.memory.prompt_context()` (up to 25 facts as `- key: value`) to the system prompt, so voice
facts reach the planner without any extra wiring.

## Card

"What do you remember" sends a `lists` card (an existing type) with each memory as a plain row (no ids, so the card's tap
actions cannot touch groceries or reminders). The card renderer shows 8 rows with the Groceries heading; a dedicated memory
card would need a change in `ui-src/cards.js`.
