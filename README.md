# SKeep for Home Assistant

The Home Assistant integration for SKeep, a self-hosted notes app (the app itself is a separate, private project).

- **To-do lists in SKeep.** Pick HA to-do lists (Shopping list, Google Tasks, ...). Each one appears in SKeep as a
  checklist note. Tick, add, rename and delete work both ways within a few seconds, including items Assist adds.
- **Actions** `skeep.create_note` and `skeep.create_reminder`, for scripts, automations and Assist. If SKeep is
  unreachable, the note is kept in HA and sent when SKeep is back.
- **Reminder notifications with buttons.** When any SKeep reminder is due (made in SKeep or by voice), HA notifies
  your phone with Done / Snooze 1 h / Tomorrow 9:00, and the buttons update SKeep. One automation does it all.
- **AI tag suggestions for SKeep**, run by HA's AI Task (`ai_task.generate_data`). SKeep asks, HA answers.
- `binary_sensor.skeep_connection` shows whether HA is connected to SKeep.

SKeep never gets a Home Assistant token. HA holds a SKeep token, which can only touch notes.

Needs SKeep 0.6.0 or newer (0.7.0 for reminder notifications) and Home Assistant 2025.8 or newer.

## Install

### 1. Get the integration into HA (HACS)

1. In HA: **HACS** → ⋮ (top right) → **Custom repositories**.
2. Repository: `https://github.com/Sknight022/SKeep-HA-Integration`. Type: **Integration**. → **Add**.
3. Search HACS for **SKeep** → **Download** → **Download**.
4. Restart Home Assistant (Settings → System → ⋮ → Restart Home Assistant).

### 2. Make a token in SKeep

In SKeep: **Settings → Devices and API tokens**. Name it `Home Assistant integration` → **Create API token** →
copy the token (it's shown only once).

The same Settings page, under **Home Assistant integration**, shows the **address for HA**
(like `http://192.168.1.50:8420`). Use that home-network address, not the Cloudflare one.

### 3. Add it in HA

1. **Settings → Devices & services → Add integration → SKeep**.
2. Paste the address and the token → **Submit**.
3. On the SKeep entry, click **Configure**:
   - **To-do lists to show in SKeep**: pick your lists.
   - **Answer SKeep's AI requests**: leave on.
   - **AI to use**: `ai_task.google_ai_task` (or leave empty for HA's default AI Task entity).

The lists appear in SKeep within a few seconds, as notes titled with each list's name.

### 4. Switch the "Create Reminder" script (when you're ready)

Your current YAML keeps working, so do this whenever suits. In the script, find the SKeep step and change only its
`action:` line, from `rest_command.skeep_reminder` to `skeep.create_reminder`. Leave its `data:` as it is. If the
step was copied from SKeep's token screen, it ends up like this:

```yaml
  - action: skeep.create_reminder
    continue_on_error: true
    data:
      text: "{{ reminder_text }}"
      due: "{{ as_datetime(reminder_datetime).replace(tzinfo=now().tzinfo).isoformat() }}"
      urgent: "{{ urgent | default(false) }}"
```

`due` can be any date and time HA understands. Without a time zone it's taken as HA's own time.
The difference you'll notice: if SKeep is off when Assist makes a reminder, HA now keeps it and sends it later
(the old step just failed quietly).

Once the script uses the new action, you can delete the `skeep_reminder:` entry under `rest_command:` in
`configuration.yaml`. (`skeep_reminder_action` and the `skeep_auth` secret are only used by SKeep's older webhook
reminder setup; step 5 doesn't need them.)

### 5. Reminder notifications (SKeep 0.7.0 and integration 0.2.0)

Do these in order, so no reminder falls between the old setup and the new one:

1. Update the integration in HACS (SKeep → Update) and restart Home Assistant.
2. In SKeep: **Settings → Reminders → Home Assistant**. Check **Send through** says *SKeep integration*, fill in
   **Notify with** (your phone's notify action, like `notify.mobile_app_your_phone`) and, if you want urgent
   reminders spoken, **Announce urgent on** (an `assist_satellite.…` entity). Save.
3. Copy the automation it shows. In HA: **Settings → Automations → Create automation → ⋮ → Edit in YAML**, paste,
   save. It's called "SKeep reminders (integration)".
4. **Disable** (don't delete) any automation that already notifies you about reminders, such as one triggered by
   your calendar. Otherwise voice reminders notify twice.
5. Back in SKeep, tick **Send reminders to Home Assistant** and press **Send test**: your phone should show a SKeep
   notification.

Voice reminders only get the new notification if your "Create Reminder" script uses `skeep.create_reminder`
(step 4 above), because that's how SKeep hears about them.

**To go back:** disable "SKeep reminders (integration)" and re-enable your old automation. Nothing else is needed.

How it behaves:
- Every reminder SKeep knows about notifies the same way. Reminders made in SKeep are also added to your calendar
  (voice ones are already there from your script).
- The notification stays until you press a button: tapping it or "Clear all" doesn't remove it (Android 14 and newer
  still lets you swipe a single notification away).
- Done marks the reminder done in SKeep (and archives it); Snooze moves its time in SKeep, and you're notified again
  then. Finishing a reminder in SKeep clears the phone notification.
- If SKeep is unreachable when you press a button, HA keeps it and sends it when SKeep is back.
- Notifications come from SKeep, so if SKeep is off when a reminder is due, the notification comes when it's back
  (up to 12 hours late).

The automation listens for the `skeep_reminder` event, which carries `event` (`scheduled`, `due`, `closed` or
`test`), `id`, `text`, `due` and `urgent`. You can build your own on it instead.

## Actions

| Action | Fields |
|---|---|
| `skeep.create_note` | `text` (required; Markdown and `#hashtags` work), `title`, `tags` (e.g. `shopping, home`) |
| `skeep.create_reminder` | `text` (required), `due`, `urgent` |
| `skeep.complete_reminder` | `id` (required): marks a reminder done |
| `skeep.snooze_reminder` | `id` (required), `minutes` (default 60) or `until` (a date and time) |

They return `{queued}` (the create actions also `id`): `queued: true` means SKeep was unreachable and HA will send
it when SKeep is back.

## How the to-do sync behaves

- HA's list is the master copy. If the same item is changed on both sides at the same moment, both versions are kept.
- Lines you add to the note that aren't checklist items (a heading, a comment) stay in SKeep and aren't sent to HA.
- Ticked items move to the bottom of the note's list, as when ticking in SKeep.
- If you move a list's note to the trash in SKeep, it comes back on the next sync. To stop syncing a list, untick it
  under **Configure**. Its note then stays in SKeep as an ordinary note.
- Item order isn't synced, and neither are due dates or descriptions on HA items. They're left as they are in HA.
- What it remembers about each list (which line is which HA item) is kept in HA, in `.storage/skeep.<entry id>`.

## Troubleshooting

- **binary_sensor.skeep_connection is off**: its `last_error` attribute says why. Check SKeep is running and the
  address is the home-network one (Settings → Devices & services → SKeep → ⋮ → Reconfigure to change it).
- **"SKeep needs a new token"**: the token was removed in SKeep. Make a new one and paste it in the repair prompt.
- **Test the AI link**: in SKeep, Settings → Home Assistant integration → **Suggest tags**.
- More detail in the log: add this to `configuration.yaml` and restart:

  ```yaml
  logger:
    logs:
      custom_components.skeep: debug
  ```

## For developers

`custom_components/skeep/todo_sync.py` holds the sync rules as plain Python. Tests:

```bash
cd ha
python -m pytest tests
```

`tests/test_mirror_e2e.py` runs the real list mirror against a real SKeep server, with Home Assistant's to-do list
faked. It only runs inside the SKeep project (where this folder is `ha/`); elsewhere those tests are skipped.
