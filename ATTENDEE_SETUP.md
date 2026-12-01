# Running Alina on a self-hosted Attendee

[Attendee](https://github.com/attendee-labs/attendee) is the meeting bot that
puts Alina into Google Meet. The university runs it itself. This guide was
written against Attendee commit `82203d3` (30 November 2026); pin that
version, because the app relies on its exact behaviour.

## 1. The Attendee server

- **Intel/AMD only.** Attendee does not build for ARM, so it cannot run on a
  DGX Spark.
- **Separate from the GPU server.** Each class runs its own Chrome. Attendee
  asks for 4 vCPU and 4 GiB per bot by default.
- **Postgres and Redis**, plus storage settings for recordings (required by
  Attendee even though this app never records).
- **One isolated container per bot.** Attendee's README says the default
  Celery mode is not for production: meetings can share audio, and a restart
  kills bots mid-class. It recommends Kubernetes.
- **Licence:** Elastic License 2.0. Get legal advice before offering it to
  other institutions.

Attendee settings that matter for privacy:

| Setting | Value | Why |
| --- | --- | --- |
| `ATTENDEE_LOG_LEVEL` | `WARNING` | At `INFO`, the logs contain students' chat messages, which deleting a class's data does not remove |
| `SAVE_BOT_LOGS_TO_DASHBOARD` | `false` | Same reason |
| `ENABLE_VIEWING_RECORDING_CONTENT` | `false` | Nobody can read transcripts or chat in the dashboard |
| `DISABLE_SIGNUP` | `true`, after creating your account | Nobody else can register |
| `SENTRY_DSN` | empty | No error reports leave the server |
| Database backups | Short retention | A backup still holds data that was deleted later |

## 2. Connect the app

In the Attendee dashboard, create an API key and copy the webhook secret from
**Settings > Webhooks**. You do not need to create a webhook there; the app
adds one to each bot. Then, in `backend/.env`:

```bash
MEETING_BOT_PROVIDER=attendee
ATTENDEE_BASE_URL=https://attendee.example.edu
ATTENDEE_API_KEY=...
ATTENDEE_WEBHOOK_SECRET=...
TOOL_BASE_URL=https://tool.example.edu   # must be https and reachable from Attendee
```

Attendee needs to reach `TOOL_BASE_URL/bot/webhook`, and the app needs to
reach `ATTENDEE_BASE_URL`. Both can be on a private network.

If Meet only admits signed-in users, follow Attendee's "Signed In Bots" guide
and set `ATTENDEE_USE_LOGIN=true`. Meet then shows the **Google account's**
name, so that name must be exactly `ALINA_NAME` and contain "AI". The app
cannot check this for you.

## 3. What the app does

- Joins with captions only and recording off, and never asks for join/leave
  (attendance) events. It uses Attendee's plain mode, not the mode designed
  to evade bot detection.
- Refuses any event without a valid signature.
- Ignores repeated deliveries, and replaces a caption that is sent again.
- Stays quiet while anyone is still speaking.
- Confirms each question by seeing it in the Meet chat, and tells the teacher
  if it does not appear.
- Deletes Attendee's captions, chat and participant list after every class,
  retrying until it works. A restart closes the interrupted class, makes the
  bot leave and deletes its data.

The result is saved as `bot_data` in each file in `backend/data/meetings/`:

| `state` | Meaning |
| --- | --- |
| `held` | The class is running |
| `pending` | The class is over; deletion is being retried. See `error` |
| `deleted` | Attendee confirmed the deletion |
| `not_found` | Attendee does not know this bot. **Check by hand** |

Alert on `not_found`, and on `pending` for more than an hour. The teacher's
transcript in `backend/data/sessions/` is separate and is not deleted.

## 4. Test in a real Meet before any class

None of this has been tried against a running Attendee or a real Google Meet
yet. Check all of it with staff only:

- [ ] Alina appears as "Alina (AI student)", waits, and is admitted
- [ ] Her introduction appears in the chat
- [ ] The teacher is recognised as host; also try a co-host, and a teacher who did not create the meeting
- [ ] Captions arrive, in the accents and language used in class
- [ ] Open microphones with background noise do not keep her quiet all the time
- [ ] A question appears in the chat and is marked `confirmed`
- [ ] Being declined, removed, and left in the lobby each give a clear message
- [ ] Plain (non-evasive) mode is admitted; if Google shows a captcha, use a signed-in account
- [ ] A 60-minute class, and the expected number of classes at once
- [ ] `bot_data` becomes `deleted`, and Attendee's database has no captions, chat or participants for that bot

To go back to Recall.ai, set `MEETING_BOT_PROVIDER=recall`. Keep the
`ATTENDEE_*` settings until no meeting is `held` or `pending`, because they
are needed to finish deleting.
