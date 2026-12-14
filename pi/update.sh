#!/bin/bash
# Run only as the Pi user. No apt, privileged installer, or sudo prompt.
set -euo pipefail
umask 077
root=${OBD_ROOT:-/opt/deepal-obd}
releases="$root/releases"
systemctl=${OBD_SYSTEMCTL:-/usr/bin/systemctl}

fail() {
    echo "$1" >&2
    exit 1
}

[ "$EUID" != 0 ] && [ -O "$releases" ] || fail "กรุณาใช้บัญชีที่ติดตั้ง OBD บน Pi"
exec 9<"$releases"
flock -n 9 || fail "กำลังอัปเดตอยู่แล้ว"
previous=$(readlink "$releases/current")
src=$(cat "$root/.source")
cd "$src" || fail "ไม่พบโฟลเดอร์ต้นฉบับของ OBD"
branch=$(git symbolic-ref --short HEAD) || fail "ไม่พบสาขา Git ที่ใช้งาน"
remote=$(git remote get-url origin) || fail "ไม่พบแหล่งอัปเดต"
export GIT_TERMINAL_PROMPT=0 GIT_ASKPASS=/bin/false SSH_ASKPASS=/bin/false
export GIT_SSH_COMMAND="ssh -o BatchMode=yes -o ConnectTimeout=15"
echo "กำลังตรวจสอบเวอร์ชันใหม่"
# For the public upstream use anonymous HTTPS even on old SSH clones.
# Keep the user's Git configuration and all stored credentials untouched.
remote=${remote%/}
case "${remote,,}" in
    https://github.com/naruenatthi-ship-it/obd|https://github.com/naruenatthi-ship-it/obd.git|\
    https://*@github.com/naruenatthi-ship-it/obd|https://*@github.com/naruenatthi-ship-it/obd.git|\
    git@github.com:naruenatthi-ship-it/obd|git@github.com:naruenatthi-ship-it/obd.git|\
    ssh://git@github.com/naruenatthi-ship-it/obd|ssh://git@github.com/naruenatthi-ship-it/obd.git)
        source_url=https://github.com/naruenatthi-ship-it/OBD.git
        auth=(-c credential.helper=) ;;
    *) source_url=origin; auth=() ;;
esac
git "${auth[@]}" -c credential.interactive=false -c http.lowSpeedLimit=100 -c http.lowSpeedTime=30 \
    fetch --quiet --no-tags --no-recurse-submodules "$source_url" "refs/heads/$branch" \
    2>/dev/null || fail "ดาวน์โหลดไม่ได้ กรุณาตรวจอินเทอร์เน็ตและสิทธิ์ Git แล้วลองใหม่"
rev=$(git rev-parse --verify 'FETCH_HEAD^{commit}')
git merge-base --is-ancestor HEAD "$rev" || fail "ประวัติ Git ต่างกัน จึงเก็บเวอร์ชันเดิมไว้"
git merge --ff-only --quiet "$rev" || fail "ปรับต้นฉบับไม่ได้ จึงเก็บเวอร์ชันเดิมไว้"
if [ "$(cat "$releases/current/.revision" 2>/dev/null || true)" = "$rev" ]; then
    echo "เป็นเวอร์ชันล่าสุดแล้ว (${rev:0:7})"
    exit 0
fi

# Archive tracked app files only. Stage and check before one atomic rename.
stage=$(mktemp -d "$releases/app.XXXXXXXX")
cleanup() {
    if [ "$(readlink "$releases/current")" != "${stage##*/}" ]; then
        rm -rf -- "$stage"
    fi
}
trap cleanup EXIT
git archive "$rev" deepal_s05 pi examples README.md | tar -x -C "$stage"
(
    cd "$stage"
    bash -n pi/obd && bash -n pi/update.sh &&
        python3 -m compileall -q deepal_s05 && python3 -m deepal_s05 --help >/dev/null
) || fail "ตรวจโปรแกรมใหม่ไม่ผ่าน จึงเก็บเวอร์ชันเดิมไว้"
printf '%s\n' "$rev" > "$stage/.revision"

activate() {
    ln -sfn -- "$1" "$releases/.next"
    mv -Tf -- "$releases/.next" "$releases/current"
}

restart_obd() {
    sudo -n "$systemctl" restart deepal-obd || return 1
    # Type=simple can report active before Python has even imported the app.
    sleep 2
    "$systemctl" is-active --quiet deepal-obd
}

activate "${stage##*/}"
if ! restart_obd; then
    activate "$previous"
    restart_obd || fail "คืนไฟล์เดิมแล้ว แต่เปิดบริการไม่ได้ กรุณาตรวจสถานะ OBD"
    fail "เปิดเวอร์ชันใหม่ไม่ได้ จึงกลับมาใช้เวอร์ชันเดิมแล้ว"
fi
trap - EXIT
# Keep the previous version for recovery and bound SD card usage.
for dir in "$releases"/app.* "$releases/initial"; do
    if [ -d "$dir" ] && [ "$dir" != "$stage" ] && [ "${dir##*/}" != "$previous" ]; then
        rm -rf -- "$dir"
    fi
done
echo "อัปเดตเสร็จแล้ว (${rev:0:7})"
