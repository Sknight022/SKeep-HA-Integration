# SKeep for Home Assistant

The Home Assistant integration for SKeep, a self-hosted notes app (the app itself is a separate, private project).

- **To-do lists in SKeep.** Pick HA to-do lists (Shopping list, Google Tasks, ...). Each one appears in SKeep as a
  checklist note. Tick, add, rename and delete work both ways within a few seconds, including items Assist adds.
- **Actions** `skeep.create_note` and `skeep.create_reminder`, for scripts, automations and Assist. If SKeep is
  unreachable, the note is kept in HA and sent when SKeep is back.
- **AI tag suggestions for SKeep**, run by HA's AI Task (`ai_task.generate_data`). SKeep asks, HA answers.
- `binary_sensor.skeep_connection` shows whether HA is connected to SKeep.

SKeep never gets a Home Assistant token. HA holds a SKeep token, which can only touch notes.

Needs SKeep 0.6.0 or newer and Home Assistant 2025.8 or newer.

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
`configuration.yaml`. Keep `skeep_reminder_action` and the `skeep_auth` secret: the phone's Done / Snooze buttons
(the "SKeep reminders" automation) still use them.

## Actions

| Action | Fields |
|---|---|
| `skeep.create_note` | `text` (required; Markdown and `#hashtags` work), `title`, `tags` (e.g. `shopping, home`) |
| `skeep.create_reminder` | `text` (required), `due`, `urgent` |

Both return `{id, queued}`: `queued: true` means SKeep was unreachable and HA will send it when SKeep is back.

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
