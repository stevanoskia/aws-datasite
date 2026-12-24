# Runs on the monitoring server and on the NAT server through an SSM association, after the lines above have written the
# agent's settings into "$new" and set SETTINGS (where they stay) and AGENT_CTL (the agent's own control program).
# Everything printed stays in AWS (the association's command output).
trap 'rm -f "$new"' EXIT

# From the repository of the server's own Amazon Linux release: the version changes only with the release
if ! rpm -q amazon-cloudwatch-agent > /dev/null; then
  dnf install -y -q amazon-cloudwatch-agent
fi

install -D -m 0644 "$new" "$SETTINGS"

# Checks the settings, replaces the earlier ones, and starts the agent now and at every boot. It leaves out a misspelt
# setting without a word: scripts/tests/test_server_metrics.py compares every key
"$AGENT_CTL" -a fetch-config -m ec2 -s -c "file:$SETTINGS"

# An agent that stops at once is started again only after a minute: by now it runs, or the apply fails
sleep 20
if ! systemctl is-active --quiet amazon-cloudwatch-agent; then
  echo "the CloudWatch agent is not running"
  journalctl --unit amazon-cloudwatch-agent --lines 30 --no-pager || true
  exit 1
fi
systemctl is-enabled --quiet amazon-cloudwatch-agent || { echo "the CloudWatch agent would not start at the next boot"; exit 1; }
echo "$(rpm -q amazon-cloudwatch-agent) running"
