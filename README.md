# NighthawkRF 2.1

NighthawkRF is a local, receive-only aviation console that combines two independent live sources in one dashboard:

- **Aircraft map:** network ADS-B positions from [ADSB.lol](https://www.adsb.lol/docs/open-data/api/) or the official [ADS-B Exchange API](https://gateway.adsbexchange.com/api/aircraft/v2/docs).
- **ATC receiver:** continuous HackRF AM reception and scanning across saved civil VHF and military UHF airband channels.

The HackRF no longer switches to 1090 MHz. It remains on airband AM while the aircraft map updates over the internet, so listening, scanning, and moving aircraft stay live at the same time.

## What changed in 2.1

- Replaced the HackRF 1090 MHz map source with direct network aircraft data.
- Added **Auto**, **ADSB.lol**, and **ADS-B Exchange** provider controls to the dashboard.
- Auto uses ADSB.lol without configuration. If an ADS-B Exchange key is configured, Auto tries ADS-B Exchange first and falls back to ADSB.lol on failure.
- Added provider health, refresh age, latency, query radius, error messages, and manual refresh.
- Normalizes callsign, registration, ICAO hex, aircraft type, altitude, speed, track, vertical rate, squawk, emergency state, ADS-B/MLAT/TIS-B source, and position fields from either provider.
- Keeps short aircraft trails across provider refreshes and removes stale targets.
- Forces the physical HackRF mission to airband AM, eliminating 1090/airband retuning and map pauses.
- Preserves the saved scan bank, fast channel retuning, squelch, monitor, browser audio, gains, diagnostics, and demo mode from 2.0.

## Provider behavior

### ADSB.lol

ADSB.lol is the default because its API is available without a key. Aircraft data is licensed under ODbL 1.0. Keep the provider attribution if you redistribute a build or publicly use the resulting database.

### ADS-B Exchange

ADS-B Exchange requires official API access and a key. NighthawkRF uses the documented v2 radius endpoint and sends the key only from the local Python backend; it is never returned to the browser API.

Set the key using either method:

```bat
set ADSBX_API_KEY=YOUR_KEY_HERE
START_NIGHTHAWKRF.bat
```

Or place it in your private `config.json`:

```json
"adsb_exchange_api_key": "YOUR_KEY_HERE"
```

Do not share a ZIP containing your key.

## Windows quick start

1. Extract the ZIP.
2. Put a PortaPack into **HackRF Mode** if applicable, then connect USB.
3. Close SDR++, Universal Radio Hacker, and anything else that might own the HackRF.
4. Double-click `START_NIGHTHAWKRF.bat`.
5. The launcher prepares a private Python environment and opens the local dashboard.
6. Save your latitude and longitude under **Map Location** so the network query covers your area.

NighthawkRF automatically searches common Radioconda, HackRF Tools, Conda, application, and PATH locations for `libhackrf`. You can also set:

```bat
set LIBHACKRF_DLL=C:\path\to\libhackrf.dll
START_NIGHTHAWKRF.bat
```

For Desktop and Start Menu shortcuts, use `INSTALL_NIGHTHAWKRF.bat`.

## Verify before using hardware

1. Run `RUN_SELF_TEST.bat` to verify configuration, provider normalization/request construction, ADS-B decoder vectors, HTTP controls, and AM audio/squelch DSP.
2. Run `START_DEMO.bat` to test simultaneous moving aircraft, scanner controls, and browser audio without hardware or an API call.
3. Run `START_NIGHTHAWKRF.bat` with the HackRF connected.

A passing self-test cannot verify your USB driver, antenna, provider account, internet connection, PortaPack mode, or local RF activity.

## Network aircraft controls

- **AUTO:** zero-config default. Uses ADSB.lol unless an ADS-B Exchange key is present; automatically falls back to ADSB.lol if ADS-B Exchange fails.
- **ADSB.LOL:** forces the public ADSB.lol provider.
- **ADS-B EXCHANGE:** forces ADS-B Exchange and shows a clear error if no valid key is configured.
- **REFRESH NOW:** wakes the network worker immediately.
- **Map Location:** changes the query center and persists it in `config.json`.

Network defaults:

```json
"network_adsb_radius_nm": 100,
"network_adsb_poll_seconds": 3.0,
"network_adsb_timeout_seconds": 10.0,
"network_adsb_stale_seconds": 30.0
```

Both providers document a maximum 250 NM point radius. NighthawkRF clamps the configured radius to `1–250 NM`.

## AM scanner

- Click **START AUDIO** to begin low-latency browser audio.
- Click a saved channel for an immediate hardware retune.
- Click **SCAN BANK** to cycle through every saved channel.
- The scanner dwells on quiet channels and hangs after signal activity.
- **MONITOR ON** bypasses squelch so you can verify raw noise/audio.
- **TEST SPEAKER** checks the browser audio engine independently of RF.

Default scan timing:

```json
"airband_scan_dwell_seconds": 0.9,
"airband_scan_hang_seconds": 2.0
```

## Gain starting points

- Airband LNA: 32 dB
- Airband VGA: 28 dB
- RF amp: off

If clipping rises, lower gain. If the noise floor is extremely low and no signals appear, raise gain gradually. The RF amp can overload around strong nearby transmitters.

## Troubleshooting

### ADSB.lol shows an error

Confirm the computer has internet access and that security software is not blocking `https://api.adsb.lol`. The last successful aircraft picture remains briefly while NighthawkRF retries.

### ADS-B Exchange rejects credentials

Confirm you have official ADS-B Exchange API access and that `ADSBX_API_KEY` or `adsb_exchange_api_key` contains the correct key. A normal map login is not necessarily API access.

### No nearby aircraft

Save the correct Map Location, increase `network_adsb_radius_nm`, and check provider health. A successful response can legitimately contain zero aircraft.

### `libhackrf was not found`

Install HackRF Tools/libhackrf or Radioconda, or set `LIBHACKRF_DLL` to the DLL.

### No USB IQ data

Put the PortaPack in HackRF Mode, reconnect USB, and close other SDR applications. Only one process can own the HackRF.

### AM is only static

Confirm the frequency and airband antenna, then use Monitor to verify the audio path. ATC is intermittent. Adjust squelch after comparing quiet-channel and active-transmission SNR.

### Browser audio does not start

Click Start Audio or Test Speaker. Browsers require a user gesture before sound starts. Current Chrome or Edge is recommended.

## Files

```text
NighthawkRF/
├─ nighthawkrf.py
├─ config.json
├─ web/index.html
├─ tests/test_core.py
├─ START_NIGHTHAWKRF.bat
├─ START_DEMO.bat
├─ RUN_SELF_TEST.bat
├─ INSTALL_NIGHTHAWKRF.bat
├─ UNINSTALL_NIGHTHAWKRF.bat
└─ requirements.txt
```

## Receive-only

NighthawkRF exposes no HackRF transmit calls or controls. Network aircraft data is informational and must not be used for flight-critical decisions. Follow the selected provider's terms and use radio reception lawfully in your jurisdiction. HackRF is a third-party platform; NighthawkRF is not an official Great Scott Gadgets, ADSB.lol, or ADS-B Exchange product.
