# Philips HomeID Airfryer for Home Assistant

Custom integration for Philips HomeID **5000 Series XXL / HD9285** airfryers
(SPECTRE platform). HD9280 and HD9255 can be selected too, but have not been
tested. Monitor and control cooking from Home Assistant dashboards,
automations, and scripts.

Supported connections:

- **Cloud (FUSION MQTT):** for appliances migrated to HomeID FUSION. This needs internet access.
- **Local network:** HTTPS, or HTTP with AES, for appliances whose account record has local credentials.
  Not yet tested with a real appliance.

All required code is included. Only `paho-mqtt` is installed automatically by
Home Assistant.

## Before you start

- Home Assistant **2025.2 or newer** (Settings → About shows your version).
- The airfryer is already set up in the official **Philips HomeID app** and works there.
  This integration uses that same account. It does not pair new appliances.
- You can receive email at your HomeID account address (for the login code).
- The airfryer is plugged in and online while you set up the integration.

## Step 1: Install the integration

Choose **one** of the two options.

### Option A: HACS (recommended, gets updates)

You need [HACS](https://hacs.xyz/docs/use/) installed in Home Assistant.

1. Click this button, or follow steps 2–5 by hand:

   [![Open in HACS](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=jkramer5103&repository=homeid-homeassistant&category=integration)

2. In Home Assistant, open **HACS** in the sidebar.
3. Click the **⋮** menu (top right) → **Custom repositories**.
4. Enter `https://github.com/jkramer5103/homeid-homeassistant`, set **Type**
   to **Integration**, and click **Add**. Close the dialog.
5. Search HACS for **Philips HomeID Airfryer**, open it, and click **Download** → **Download**.
6. Restart Home Assistant: **Settings → System → ⏻ (top right) → Restart Home Assistant**.

### Option B: Manual copy

1. Download this repository: **Code → Download ZIP** on GitHub, then unzip it.
2. Open your Home Assistant configuration folder, the folder that contains
   `configuration.yaml`. You can use the *Samba share*, *Studio Code Server*, or
   *Terminal & SSH* add-on, or `/config` in a Docker install.
3. If there is no `custom_components` folder there, create it.
4. Copy the folder `custom_components/homeid_airfryer` from the ZIP into it, so
   that this file exists:

   ```text
   config/custom_components/homeid_airfryer/manifest.json
   ```

5. Restart Home Assistant: **Settings → System → ⏻ → Restart Home Assistant**.

## Step 2: Add your airfryer

1. Click this button, or go to **Settings → Devices & services → + Add integration**
   and search for **Philips HomeID Airfryer**:

   [![Add integration](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=homeid_airfryer)

   If it does not appear, the restart did not pick up the files. Check the
   path from Step 1, clear the browser cache, and restart again.

2. **HomeID account:** enter the email address you use in the HomeID app and click **Submit**.
3. **Enter login code:** HomeID emails you a code. Enter it and click **Submit**.
   The code expires after a few minutes. If it fails, close the dialog and start again.
4. **Select airfryer:**
   - **Appliance:** your airfryer, listed with its MAC address.
   - **Model:** the model on the type plate under the appliance (HD9285 for the 5000 Series XXL).
   - **Connection:**
     - **Cloud (FUSION):** use this unless you know otherwise. Leave the LAN address empty.
     - **Local network:** only if your account has local credentials for the appliance.
       Enter its IP address (find it in your router; give it a fixed/DHCP-reserved
       address). Tick **HTTP with AES** only for older appliances that do not use HTTPS.
5. Click **Submit**. Home Assistant connects once to check that the airfryer
   responds, then creates the **Airfryer** device. Assign an area if you want.

Your device is at **Settings → Devices & services → Philips HomeID Airfryer → 1 device**.

## Step 3: Add the airfryer card

The integration ships its own dashboard card; nothing extra to install. Edit a
dashboard → **+ Add card** → search for **HomeID Airfryer**, or paste this into
a manual card:

```yaml
type: custom:homeid-airfryer-card
device_id: <airfryer device id>   # pre-filled when added from the card picker
```

- **Before a cook:** set temperature and time with the − / + buttons (hold to
  repeat), or tap one of your presets, then **Start**. The button shows when
  the food will be ready.
- **Presets:** set a temperature and time, tap **Save as preset**, and name it.
  Tap the pencil to delete presets. They are stored in Home Assistant, so every
  phone and tablet sees the same list.
- **During a cook:** a live countdown with the finish time, −1 / +1 min, Pause /
  Resume and Stop.
- Problems (drawer open, appliance unreachable, a refused command) are shown in
  the card. While a command runs its buttons are disabled, so a double tap can
  never send it twice.

### If setup fails

| Message | What to do |
| --- | --- |
| *Could not connect to the airfryer* | Plug it in, check it works in the HomeID app, then retry. |
| *The code or account was rejected* | Request a new code: close the dialog and start again. |
| *Not a fully registered HomeID account* | Open the HomeID app and finish registration/consents. |
| *No local credentials for this appliance* | Choose **Cloud (FUSION)** instead. |
| *No appliances were found* | Make sure you used the same email as in the HomeID app. |

When HomeID asks you to log in again later (Home Assistant shows a
**Repair / Reconfigure** notice), click it and enter a fresh emailed code. Your
entities and automations are kept.

Each login creates its own token chain. Do not copy one refresh token into
several clients (for example, this integration and the `homeid` CLI). A client
that rotates the token can invalidate the other's copy.

### Updating and removing

- **HACS:** when an update appears, click **Update** in HACS and restart.
- **Manual:** replace the `homeid_airfryer` folder and restart.
- **Remove:** Settings → Devices & services → Philips HomeID Airfryer → ⋮ → **Delete**.
  Then remove it in HACS (or delete the folder) and restart.

### Debug logging

For a bug report, add this to `configuration.yaml`, restart, and reproduce the
problem. Then open **Settings → System → Logs**. Diagnostics from the device page
(**Download diagnostics**) are safe to share: credentials are redacted.

```yaml
logger:
  logs:
    custom_components.homeid_airfryer: debug
```

## Entities

| Entity | Purpose |
| --- | --- |
| `sensor.*_state` | `standby`, `idle`, `setting`, `cooking`, `pause`, `finish` |
| `sensor.*_remaining_time` | Countdown; 0 when nothing is cooking |
| `sensor.*_finish_time` | When the running cook will be done (timestamp) |
| `sensor.*_total_cook_time`, `sensor.*_target_temperature` | Settings of the current cook |
| `sensor.*_error_code` (diagnostic), `binary_sensor.*_problem` | Appliance error reporting |
| `binary_sensor.*_drawer`, `binary_sensor.*_cooking` | Drawer open; cook running or paused |
| `number.*_temperature`, `number.*_cook_time` | Settings for the next **Start**; live settings during a cook |
| `button.*_start`, `*_pause`, `*_resume`, `*_stop` | Controls |

During a cook the numbers show and change the running cook. Over the cloud,
cook time is the **total** cook time, because the appliance's cloud control
port has no remaining-time field (use `add_time` to extend by minutes).

Every command is confirmed by the state the appliance reports, not just by the
acknowledgement, and is sent once. Start refuses straight away when the drawer
is open. A second command while one is still running is refused instead of
queued, so nothing happens twice.

## Services

All services return the confirmed status as response data.

```yaml
action: homeid_airfryer.start_cooking
data:
  device_id: <airfryer device id>
  preset: Fries           # a preset saved on the card, or give both of:
  temperature: 180        # 40–200 °C (104–400 °F with fahrenheit: true)
  duration: "00:15:00"    # 1–60 minutes
```

A preset fills in whatever you leave out, so `preset: Fries` with
`duration: "00:10:00"` uses the preset's temperature for 10 minutes.

```yaml
action: homeid_airfryer.add_time       # running or paused cook
data:
  device_id: <airfryer device id>
  duration: "00:02:00"                  # negative values shorten it
```

`homeid_airfryer.pause`, `resume` and `stop` take only `device_id`.

```yaml
action: homeid_airfryer.update_settings   # active or paused cook
data:
  device_id: <airfryer device id>
  temperature: 190
  remaining: "00:05:00"   # local connection only; over the cloud use
                          # duration: total cook time
```

Example automation, to notify when food is ready. Firmware 0.5.6 over FUSION
went from `cooking` straight to `idle` when the timer ran out, without
reporting `finish`, so the trigger accepts both. A stop goes to `standby`
instead, so this does not fire when you cancel a cook.

```yaml
triggers:
  - trigger: state
    entity_id: sensor.airfryer_state
    from: cooking
    to: [finish, idle]
actions:
  - action: notify.notify
    data:
      message: The airfryer is done.
```

## Updates and polling

Over the cloud the appliance pushes every change, and Home Assistant shows it
the moment it arrives (typically within a second of a command). Polling only
fills gaps: every 10 s during a cook and every 30 s otherwise (5 s and 15 s on
a local connection). The finish time is computed once from the appliance's
countdown, so the card's timer runs smoothly between updates. If the appliance
is offline, its entities become unavailable until it reconnects.

When off, the HD9285 (firmware 0.5.6) puts its cooking controller to sleep
while Wi-Fi stays connected. Polling does not wake it; the state comes from
the Philips cloud's latest report. A command wakes it directly.

## Validation status

Verified live on 2026-12-10 with an HD9285 (firmware 0.5.6) over FUSION in Home
Assistant, including real heating cooks started from the services and from
the card:

| Action | Confirmed in |
| --- | --- |
| Start from standby (160 °C, 3 min) | 2.5–3 s |
| Add / remove a minute | 1–1.5 s, finish time moves with it |
| Pause, resume | about 1 s each; finish time shifts by the paused time |
| Stop | 2–3 s, back to `standby` |
| Start with the drawer open | refused in about 1.3 s, nothing sent |
| Second tap while a command runs | refused straight away; the first one completes |

Edge cases the appliance rarely shows (dropped acknowledgements, busy replies,
sleep) are covered by tests against a simulated appliance that behaves like the
real one. Other models and the local-network connection have not been tested
with a real appliance.

**Known issue:** once, a stop sent a couple of seconds after a cook started was
reported by the airfryer as done, but the cook kept running. It did not happen
again in repeated tries. If you see it, open an issue and attach the
diagnostics download from the device page; it includes the recent messages
exchanged with the airfryer.

## Development

```sh
python -m venv .venv && .venv/bin/pip install -r requirements_test.txt ruff
.venv/bin/pytest -q
.venv/bin/ruff check .
```

The appliance client in `custom_components/homeid_airfryer/homeid` is bundled from
the homeid-python project; `SOURCE` records the commit. To update it from a checkout:

```sh
scripts/sync_library.sh /path/to/homeid-python
```

Licensing of the bundled protocol code: see [third-party notices](THIRD_PARTY_NOTICES.md).

## License

[BSD 2-Clause](LICENSE). The bundled protocol code in
`custom_components/homeid_airfryer/homeid/_vendor` keeps its own BSD 2-Clause
license and copyright (Renaud Allard). See [third-party notices](THIRD_PARTY_NOTICES.md).

This project is not affiliated with or endorsed by Philips or Versuni.
