#!/usr/bin/env bash
# =====================================================================
# Konfiguracja PipeWire + Acoustic Echo Cancellation (WebRTC AEC3)
# dla komputerów przy bramach (ARM64 Linux z kartą dźwiękową ALSA).
# Wystawia wirtualne urządzenia:
#   - mikrofon z wyciętym echem: doorbell_aec_source
#   - głośnik referencyjny:      doorbell_aec_sink
# =====================================================================
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
    echo "Uruchom ten skrypt z uprawnieniami root (sudo ./setup_pipewire_aec.sh)"
    exit 1
fi

echo "[1/3] Instalacja pakietów PipeWire, modułu echo-cancel i narzędzi V4L2/PortAudio..."
apt-get update
apt-get install -y \
    pipewire \
    pipewire-audio-client-libraries \
    pipewire-pulse \
    pipewire-bin \
    wireplumber \
    libpipewire-0.3-modules \
    libportaudio2 \
    v4l-utils \
    ffmpeg

echo "[2/3] Tworzenie konfiguracji WebRTC Echo Cancellation (/etc/pipewire/pipewire.conf.d/99-doorbell-aec.conf)..."
mkdir -p /etc/pipewire/pipewire.conf.d

cat >/etc/pipewire/pipewire.conf.d/99-doorbell-aec.conf <<'EOF'
context.modules = [
    {
        name = libpipewire-module-echo-cancel
        args = {
            library.name  = aec/libspa-aec-webrtc
            node.latency  = 960/48000
            aec.args = {
                webrtc.gain_control = true
                webrtc.noise_suppression = true
                webrtc.extended_filter = true
            }
            capture.props = {
                node.name = "Echo Cancellation Capture"
            }
            source.props = {
                node.name = "doorbell_aec_source"
                node.description = "Doorbell Microphone (AEC)"
                media.class = "Audio/Source"
            }
            sink.props = {
                node.name = "doorbell_aec_sink"
                node.description = "Doorbell Speaker (AEC)"
                media.class = "Audio/Sink"
            }
            playback.props = {
                node.name = "Echo Cancellation Playback"
            }
        }
    }
]
EOF

echo "[3/3] Gotowe! Upewnij się, że dla użytkownika usługi (np. 'greg') włączony jest linger:"
echo "  sudo loginctl enable-linger greg"
echo "  sudo -u greg XDG_RUNTIME_DIR=/run/user/\$(id -u greg) systemctl --user enable --now pipewire pipewire-pulse wireplumber"
echo "Następnie przetestuj tor audio poleceniem: ./gate-ctl test audio-loopback"
