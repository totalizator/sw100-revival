#!/bin/bash
# A throwaway Lyrion server plus a small radio station for tests/test_lyrion.py, on a Docker network without internet access.
#   bash tests/lyrion_server.sh start | stop        (then: SW100_LMS_DIR=... bash tests/run_all.sh)
D=${SW100_LMS_DIR:-/tmp/sw100-revival-lms}; NET=sw100revivaltest; HERE=$(cd "$(dirname "$0")" && pwd)
addr() { docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$1"; }
stop() { docker rm -f sw100-revival-lms sw100-revival-radio >/dev/null 2>&1; docker network rm $NET >/dev/null 2>&1; }
case "${1:-}" in
  stop) stop; echo "stopped (test files are still in $D)" ;;
  start) stop; mkdir -p "$D/music/Test Album"
    python3 - "$D" <<'P' || exit 1
import subprocess, sys
d = sys.argv[1]; ff = ["ffmpeg", "-loglevel", "error", "-y"]
for t in range(3):                                  # every 4-byte frame is different, so any position can be recognised
    raw = b"".join((i % 30000 + 1).to_bytes(2, "little") + (i // 30000 + 1 + 20 * t).to_bytes(2, "little") for i in range(6 * 44100 + 100 * t)); open(f"{d}/t{t}.raw", "wb").write(raw)
    subprocess.run([*ff, "-f", "s16le", "-ar", "44100", "-ac", "2", "-i", f"{d}/t{t}.raw", "-metadata", f"title=Track {t+1}", "-metadata", "album=Test Album", "-metadata", "artist=Tester", "-metadata", f"track={t+1}", f"{d}/music/Test Album/{t+1}.flac"], check=True)
subprocess.run([*ff, "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100", "-af", "volume=12dB", "-t", "40", "-ac", "2", "-b:a", "128k", f"{d}/radio.mp3"], check=True)
P
    docker network create --internal $NET >/dev/null || exit 1
    docker run -d --rm --name sw100-revival-lms --network $NET --memory 700m -v "$D/music:/music:ro" lmscommunity/lyrionmusicserver:9.0.2 >/dev/null || exit 1
    docker run -d --rm --name sw100-revival-radio --network $NET --memory 100m -v "$D/radio.mp3:/radio.mp3:ro" -v "$HERE/radio.py:/radio.py:ro" python:3.10-slim-bookworm python3 -u /radio.py /radio.mp3 >/dev/null || exit 1
    IP=$(addr sw100-revival-lms); addr sw100-revival-radio > "$D/radio"
    rpc() { curl -s -m 5 -d "{\"id\":1,\"method\":\"slim.request\",\"params\":[\"\",$1]}" "http://$IP:9000/jsonrpc.js"; }
    for _ in $(seq 40); do curl -s -m 2 -o /dev/null "http://$IP:9000/" && break; sleep 1; done
    rpc '["pref","wizardDone","1"]' >/dev/null; rpc '["pref","mediadirs",["/music"]]' >/dev/null; rpc '["rescan"]' >/dev/null
    for _ in $(seq 20); do rpc '["serverstatus",0,1]' | grep -q '"info total songs":3' && { echo "$IP" > "$D/ip"; echo "ready: $IP"; exit 0; }; sleep 1; done; echo "the scan did not finish"; exit 1 ;;
  *) echo "usage: $0 start | stop"; exit 2 ;;
esac
