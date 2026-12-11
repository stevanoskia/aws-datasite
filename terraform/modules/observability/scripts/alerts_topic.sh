# Monitoring server only, before install.sh: the address (ARN) of the topic that Grafana sends its alerts to. It holds
# the account's number, and these files go through public pipeline logs, so the server puts it together itself.
# install.sh moves "$new" into the project's folder, where Docker Compose reads .env by itself.
account="$(aws sts get-caller-identity --region "$REGION" --query Account --output text)"
if ! printf '%s\n' "$account" | grep -qxE '[0-9]{12}'; then
  echo "alerts: AWS did not say which account this is, so Grafana would have no topic to send to"
  exit 1
fi
echo "ALERTS_TOPIC_ARN=arn:aws:sns:$REGION:$account:$ALERTS_TOPIC" > "$new/.env"
echo "alerts: Grafana sends to the topic $ALERTS_TOPIC"
