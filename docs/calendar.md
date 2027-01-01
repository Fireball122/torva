# Family calendar

The calendar works without any account: "put dentist on my calendar Friday at 3" keeps the event with the reminders
(a time rings, a day on its own does not) and it shows up on the calendar and in the briefing. Torva can also read
calendars from private ICS links; those are read-only. Ask things like "what's on my calendar", "what's on tomorrow", "what's on this week", "when is my next
appointment", "am I free at 3 tomorrow" or "what's on Sam's calendar". The answer is spoken briefly (the next three
events plus "and N more") and the full list appears on a calendar card.

## Configure

Set one line in `.env`:

```
TORVA_CALENDAR_ICS="home=https://example.com/home.ics,Sam=webcal://example.com/sam.ics"
```

- Comma separated `name=link` pairs. The name is what you say ("Sam's calendar") and what the card shows. Matching
  is case-insensitive and also matches part of a name.
- A link with no name gets "calendar 1", "calendar 2", and so on.
- `webcal://` links are fetched as `https://`.
- Times are shown in the zone from `TORVA_TIMEZONE`.
- Apply the change with `docker compose up -d --force-recreate`. Feeds are cached for about five minutes. If a refresh fails, the
  last copy is used so the card does not go blank.

Without a link only the events kept by Torva are shown. If one feed cannot be reached, Torva names it ("I couldn't
reach Sam's calendar") and still shows the others.

## Get a private ICS link

### Google Calendar

1. Open Google Calendar on a computer, hover the calendar under "My calendars", click the three dots, then
   "Settings and sharing".
2. Scroll to "Integrate calendar".
3. Copy "Secret address in iCal format" (it ends in `basic.ics`). Do not use the public address.
4. To invalidate a leaked link, use "Reset" next to it.

### iCloud

1. Open Calendar on a Mac (or iCloud.com), click the broadcast icon next to the calendar, or right-click it and choose
   "Share Calendar".
2. Tick "Public Calendar" and copy the link. It is a `webcal://` address. Anyone with the link can read the calendar,
   so keep it private. Untick the option to revoke it.

### Nextcloud

1. Open the Calendar app, click the three dots next to the calendar, then "Copy private link" (or "Share" and the
   link icon).
2. Add `?export` to the end of the link so it returns an ICS file, for example
   `https://cloud.example.com/remote.php/dav/public-calendars/TOKEN?export`. A calendar shared by public link works
   without a password.

## Privacy

- The links are secrets: anyone who has one can read that calendar. Keep them in `.env`, never in `config.yaml`, git,
  screenshots or chat.
- Torva never speaks, logs or shows a link. Error messages name only the calendar, for example "Sam's calendar".
- Calendar text is treated as data to read, never as instructions.
- Events are fetched on request and kept in memory only, for about five minutes.
