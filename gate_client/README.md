# Agent Bramy (`gate_client`) — Wariant B

Odchudzony agent sprzętowy działający na komputerach ARM64 Linux przy bramach (`przod`, `tyl`).
Komunikuje się wyłącznie w sieci LAN z **DoorbellCentral** (HTTP + WebSocket), serwerem **LiveKit** (WebRTC audio/wideo) oraz niezależnym serwerem RFID **`auth_server`** (TCP AES-256-GCM).

## Instalacja na bramie (ARM64 Linux)

1. Zainstaluj PipeWire i systemowe kasowanie echa akustycznego (WebRTC AEC3):
   ```bash
   sudo bash gate_client/scripts/setup_pipewire_aec.sh
   sudo loginctl enable-linger greg
   sudo -u greg XDG_RUNTIME_DIR=/run/user/$(id -u greg) systemctl --user enable --now pipewire pipewire-pulse wireplumber
   ```

2. Zainstaluj zależności Python w środowisku wirtualnym:
   ```bash
   python3 -m venv venv
   ./venv/bin/pip install -r gate_client/requirements.txt
   ```

3. Utwórz `gate_client/config.local.json` z identyfikatorem bramy i kluczem wygenerowanym w Panelu Admina Centrali:
   ```json
   {
     "central": {
       "gate_id": "front",
       "base_url": "http://10.47.34.48:8000",
       "shared_secret": "WKLEJ_KLUCZ_Z_PANELU_ADMINA"
     },
     "serial_buttons": {
       "enabled": true,
       "all_code": "000000000000",
       "all_comment": "Przycisk ogólny (wszyscy)",
       "targets": [
         {
           "code": "000000000001",
           "target_id": "pietro_1",
           "comment": "Pierwsze piętro"
         },
         {
           "code": "000000000002",
           "target_id": "pietro_2",
           "comment": "Drugie piętro"
         }
       ]
     },
     "mailbox": {
       "enabled": true
     }
   }
   ```
   *(Wszystkie pozostałe 12-znakowe kody HEX odczytane na tym samym porcie szeregowym UART są automatycznie przekazywane jako karty RFID do `auth_server`.)*

4. Skopiuj usługę `etc_systemd_system_doorbell.service` do `/etc/systemd/system/doorbell.service` i uruchom:
   ```bash
   sudo systemctl daemon-reload
   sudo systemctl enable --now doorbell.service
   ```

---

## Zdalna diagnostyka i testy po SSH (`gate-ctl`)

Narzędzie `gate-ctl` automatycznie łączy się z działającą usługą `doorbell.service` przez lokalne gniazdo Unix (`/run/doorbell/gate-ctl.sock`), dzięki czemu możesz testować przekaźnik, diody, kamerę, audio i RFID **bez zatrzymywania usługi i bez błędu `Device or resource busy`**:

```bash
chmod +x gate_client/gate-ctl

# Pełny audyt sprzętu, AEC audio, RFID oraz autoryzacji z Centralą
./gate_client/gate-ctl doctor

# Bieżący status demona, połączenia WebSocket i pokoju WebRTC
./gate_client/gate-ctl status

# Test przekaźnika zamka, diod LED i brzęczyka
./gate_client/gate-ctl test unlock --duration 3
./gate_client/gate-ctl test leds --mode waiting
./gate_client/gate-ctl test buzzer --count 2

# Podgląd wciśnięć fizycznego przycisku dzwonka na żywo
./gate_client/gate-ctl test button --timeout 15

# Testy audio i pętli zwrotnej mikrofon (AEC) -> głośnik
./gate_client/gate-ctl test audio gate_open
./gate_client/gate-ctl test audio transfer
./gate_client/gate-ctl test audio-loopback --seconds 4

# Test zrzutu zdjęcia JPEG z kamery USB
./gate_client/gate-ctl test snapshot --out /tmp/snap.jpg

# Test skrzynki na listy (odczyt czujnika + symulacja wysłania powiadomienia do aplikacji Android)
./gate_client/gate-ctl test mailbox read
./gate_client/gate-ctl test mailbox sim-full
./gate_client/gate-ctl test mailbox sim-empty

# Test weryfikacji karty RFID z auth_server oraz podgląd odczytów czytnika
./gate_client/gate-ctl test rfid-verify 00001234ABCD
./gate_client/gate-ctl test rfid-listen --timeout 15

# Symulacja pełnego dzwonka do Centrali (ogólny lub konkretny przycisk) oraz test pokoju LiveKit WebRTC
./gate_client/gate-ctl test ring
./gate_client/gate-ctl test ring --target pietro_1 --label "Pierwsze piętro"
./gate_client/gate-ctl test webrtc --seconds 10
```
