# `gate_client` — ARM64 Embedded Gate Agent & SSH Diagnostics Guide

`gate_client` is the hardware controller daemon running on each ARM64 Linux single-board computer (SBC) mounted at a physical gate. It bridges physical peripherals (GPIO buttons, lock relays, LEDs, buzzer, USB V4L2 camera, PipeWire AEC microphone/speaker, shared UART keypad/RFID reader, and mailbox sensor) with **DoorbellCentral** and **LiveKit SFU** over the local network.

---

## Hardware & Peripherals Mapping (Default)

Defaults are defined in `config.default.json` and selectively overridden per unit in `config.local.json`:

| Function | Interface / Line | Active Logic / Notes |
| :--- | :--- | :--- |
| General Doorbell Button | GPIO line `13` (`gpiochip1`) | Input, `active_low: true`, internal `pull_up` (60 ms software debounce + latch) |
| Red Status LED | GPIO line `14` | Output, `active_low: true` (error / RFID rejected) |
| Blue Status LED | GPIO line `15` | Output, `active_low: true` (heartbeat blink / rapid ring waiting) |
| Gate Lock Relay | GPIO line `16` | Output, `active_low: false` (energized for `gate_hold_time_sec`) |
| Buzzer | GPIO line `18` | Output, `active_low: false` (audible chime & RFID feedback) |
| Mailbox Sensor *(optional)* | GPIO line `19` | Input, `active_low: true`, `pull_up`, configurable `debounce_sec` |
| Mailbox Local LED *(optional)* | GPIO line `20` | Output, `active_low: true` |
| UART Keypad + RFID Reader | `/dev/ttyS1` @ `9600 bps` | 14-byte frames: `0x02` + 12 ASCII HEX + `0x03` |
| USB Camera | `/dev/video0` | V4L2 MJPEG/BGR `640x480 @ 15 fps` (opened strictly on demand) |
| Duplex Audio (AEC) | `doorbell_aec_source` / `doorbell_aec_sink` | 48 kHz mono PCM via PipeWire `libpipewire-module-echo-cancel` |

---

## Configuration Reference (`config.local.json`)

Only keys that differ from `config.default.json` need to be specified. Changes are automatically detected and hot-reloaded every ~2 seconds (GPIO line changes automatically re-request kernel lines).

```json
{
  "central": {
    "gate_id": "front",
    "base_url": "http://10.47.34.48:8000",
    "shared_secret": "SECRET_FROM_ADMIN_PANEL"
  },
  "media": {
    "camera_device": "/dev/video0",
    "audio_input_device": "doorbell_aec_source",
    "audio_output_device": "doorbell_aec_sink"
  },
  "serial_buttons": {
    "enabled": true,
    "cooldown_sec": 2.0,
    "all_code": "000000000000",
    "all_comment": "Wszyscy (przycisk ogólny)",
    "targets": [
      { "code": "000000000001", "target_id": "pietro_1", "comment": "Pierwsze piętro" },
      { "code": "000000000002", "target_id": "pietro_2", "comment": "Drugie piętro" }
    ]
  },
  "rfid": {
    "enabled": true,
    "serial_port": "/dev/ttyS1",
    "auth_server_ip": "10.47.34.46",
    "auth_server_port": 5005,
    "aes_key_pem_path": "/home/greg/Brama/gate_key.pem"
  },
  "mailbox": {
    "enabled": true
  }
}
```

### Shared UART Dispatch Rules
When a 14-byte UART frame arrives on `rfid.serial_port`:
1. If the 12-HEX code equals `serial_buttons.all_code` → sends a general ring (`POST /internal/gates/{gate_id}/ring`) with a fresh USB camera snapshot.
2. If the code matches an entry in `serial_buttons.targets` → sends a targeted ring (`POST /internal/gates/{gate_id}/ring/{target_id}`) with the comment label and snapshot.
3. Any other 12-HEX code → encrypted with AES-256-GCM and verified against `auth_server`; if granted, unlocks the relay while muting any active WebRTC mic so relay/WAV sounds do not blast callers.

---

## PipeWire Acoustic Echo Cancellation Setup

Run the bundled setup script once as root on the gate SBC:
```bash
sudo ./scripts/setup_pipewire_aec.sh
sudo loginctl enable-linger <service_user>
sudo -u <service_user> XDG_RUNTIME_DIR=/run/user/$(id -u <service_user>) \
    systemctl --user enable --now pipewire pipewire-pulse wireplumber
```

This creates `/etc/pipewire/pipewire.conf.d/99-doorbell-aec.conf` exposing `doorbell_aec_source` (echo-cancelled microphone) and `doorbell_aec_sink` (reference speaker). Verify active nodes with:
```bash
XDG_RUNTIME_DIR=/run/user/$(id -u) pactl list short sources
XDG_RUNTIME_DIR=/run/user/$(id -u) pactl list short sinks
```

---

## Remote SSH Testing & Commissioning Playbook (`gate-ctl`)

Connect to the gate SBC over SSH and verify every subsystem without stopping `doorbell.service`:

### Step 1 — System Health Audit
```bash
./gate-ctl doctor
./gate-ctl status
```
Confirm every check prints `[ OK ]`, `ws_connected: true`, and `Centrala HTTP Auth` displays the expected gate name.

### Step 2 — Actuators & Inputs (GPIO)
```bash
# Relay & gate_open confirmation audio (custom 2-second pulse)
./gate-ctl test unlock --duration 2

# Indicator LED animations & buzzer
./gate-ctl test leds --mode waiting --duration 4
./gate-ctl test leds --mode rfid-ok --duration 2
./gate-ctl test leds --mode rfid-fail --duration 2
./gate-ctl test buzzer --count 2

# Watch physical button presses live (press the physical gate button during the 15s window)
./gate-ctl test button --timeout 15
```

### Step 3 — Audio Path, AEC Loopback & USB Camera
```bash
# Play local WAV prompt through PipeWire/ALSA queue
./gate-ctl test audio gate_open

# Record 4s from AEC microphone and play back on gate speaker (verifies mic gain & speaker)
./gate-ctl test audio-loopback --seconds 4

# Capture JPEG snapshot and check capture latency (typically 80–250 ms)
./gate-ctl test snapshot --out /tmp/gate_test.jpg
```

### Step 4 — End-to-End Ringing & WebRTC Media Pipeline
```bash
# General doorbell ring (all recipients per active schedule)
./gate-ctl test ring

# Targeted multi-button ring (e.g., First Floor only)
./gate-ctl test ring --target pietro_1 --label "Pierwsze piętro"

# Join diagnostic LiveKit room `diag_<gate_id>` and verify video frames published
./gate-ctl test webrtc --seconds 10
```

### Step 5 — Mailbox Sensor & Mobile Push Simulation
```bash
# Inspect live reed switch state & toggle local LED
./gate-ctl test mailbox read
./gate-ctl test mailbox led-on
./gate-ctl test mailbox led-off

# Simulate mail delivery & mailbox emptying all the way to Android notifications
./gate-ctl test mailbox sim-full
./gate-ctl test mailbox sim-empty
```

### Step 6 — Shared UART Multi-Button & RFID Verification
```bash
# Test encrypted TCP handshake & verdict against auth_server for a specific keyfob
./gate-ctl test rfid-verify 00001234ABCD

# Watch live UART events parsed by the running daemon
./gate-ctl test rfid-listen --timeout 20

# Inspect raw hex bytes from a new keypad button (stop service first!)
sudo systemctl stop doorbell.service
./gate-ctl --standalone test rfid-listen --timeout 20
sudo systemctl start doorbell.service
```
