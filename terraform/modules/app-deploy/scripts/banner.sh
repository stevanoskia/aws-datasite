# Switches the maintenance banner of the shop's pages, on the app server through SSM Run Command. The values above this line
# come from Terraform; Mode is the only input, and SSM accepts only the two words.
#
#   maintenance   every page says so from its next load on, whatever the alerts say; for 12 hours at most
#   automatic     the alerts decide again
#
# Exit codes, the only thing the pipeline reads:
#    0  done; for maintenance: seen on a page
#   14  refused: another word
#   15  the running app doesn't show it: nothing changed
set -euo pipefail
umask 022 # the app reads the file as another user

mode="{{ Mode }}"
until_file="$STATE/banner/maintenance-until" # the app sees this folder, read-only (deploy.sh)

case "$mode" in
  automatic)
    rm -f "$until_file"
    echo "automatic: the alerts decide"
    exit 0
    ;;
  maintenance) ;;
  *) exit 14 ;;
esac

# An end, so that a forgotten banner is gone by the next morning: the server stops at 19:00 and starts at 07:00
install -d -m 0755 "$STATE/banner"
before="$(cat "$until_file" 2> /dev/null || true)" # already on: until then
date -d "+12 hours" +%s > "$until_file.new"
mv -f "$until_file.new" "$until_file"

# The order form: the page that needs no database. Some tries, because a deployment may be starting a version right now
for _ in $(seq 1 10); do
  if curl -fsS --max-time 5 "http://127.0.0.1:$PORT/shop/order" | grep -qF 'class="banner maintenance"'; then
    echo "maintenance until $(date -d "@$(cat "$until_file")")"
    exit 0
  fi
  sleep 2
done
if [ -n "$before" ]; then echo "$before" > "$until_file"; else rm -f "$until_file"; fi
echo "the running app doesn't show it"
exit 15
