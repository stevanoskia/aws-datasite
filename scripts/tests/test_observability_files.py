"""The container files of the monitoring server and the app server's collector (terraform/modules/observability/files).

What would hurt: a port open beyond the server, a container without memory limit taking the 2 GB server down,
an image that changes under us, dashboards that query metrics the app does not have, the database's password
anywhere but in a file readable by the exporter only, or a dashboard that queries CloudWatch (paid per query) all day.
"""

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FILES = ROOT / "terraform/modules/observability/files"
OBS = (FILES / "obs/compose.yaml").read_text(encoding="utf-8")
APP = (FILES / "app/compose.yaml").read_text(encoding="utf-8")


def services(compose: str) -> dict[str, str]:
    """Each service's block of text, by name (two-space indented names under 'services:')."""
    body = compose.split("\nservices:\n", 1)[1].split("\nvolumes:\n", 1)[0]
    parts = re.split(r"^  ([a-z0-9-]+):\n", body, flags=re.MULTILINE)
    return dict(zip(parts[1::2], parts[2::2]))


def published_ports(block: str) -> list[str]:
    match = re.search(r"^    ports:\n((?:      - .*\n)+)", block, re.MULTILINE)
    return re.findall(r'- "([^"]+)"', match.group(1)) if match else []


def test_every_container_has_a_memory_limit_and_restarts():
    for compose in (OBS, APP):
        for name, block in services(compose).items():
            assert re.search(r"^    mem_limit: \d+m$", block, re.MULTILINE), f"{name}: no memory limit"
            assert "restart: unless-stopped" in block, f"{name}: does not come back after a restart of the server"


def test_every_container_logs_to_cloudwatch_without_ever_waiting_for_it():
    for compose in (OBS, APP):
        options = re.search(r"^x-log-options: &log-options\n((?:  .*\n)+)", compose, re.MULTILINE)
        assert options, "no shared log options"
        for line in ("awslogs-region: ${region}", "awslogs-group: ${log_group}", "mode: non-blocking"):
            assert f"  {line}\n" in options.group(1), f"log options lack {line}"
        assert re.search(r"^  max-buffer-size: \d+m$", options.group(1), re.MULTILINE)
        for name, block in services(compose).items():
            expected = f"    logging:\n      driver: awslogs\n      options:\n        <<: *log-options\n        awslogs-stream: {name}\n"
            assert expected in block, f"{name}: its output does not go to CloudWatch, or not in a stream of its own"


def test_every_image_comes_from_the_pinned_list():
    for compose in (OBS, APP):
        for name, block in services(compose).items():
            assert re.search(r"^    image: \$\{images\.[a-z0-9_]+\}$", block, re.MULTILINE), f"{name}: image not from var.images"


def test_the_monitoring_server_s_containers_leave_it_half_a_gigabyte():
    limits = {name: int(re.search(r"^    mem_limit: (\d+)m$", block, re.MULTILINE).group(1)) for name, block in services(OBS).items()}
    assert sum(limits.values()) <= 1536, f"{limits}: the server has 2 GB, and the system, Docker and the agents need a share"


def test_only_prometheus_and_the_traces_receiver_are_reachable_from_other_servers():
    open_ports = {name: [port for port in published_ports(block) if not port.startswith("127.0.0.1:")] for name, block in services(OBS).items()}
    # The security group opens the same two for the app server. What Tempo answers questions on is not one of them
    assert {name: ports for name, ports in open_ports.items() if ports} == {
        "prometheus": ["${prometheus_port}:9090"],
        "tempo": ["${traces_port}:4318"],
    }


TEMPO = (FILES / "obs/tempo.yaml").read_text(encoding="utf-8")


def test_the_trace_store_gets_no_rights_and_keeps_its_data_in_a_volume():
    tempo = services(OBS)["tempo"]
    for line in ("read_only: true", "cap_drop: [ALL]", "security_opt: [no-new-privileges:true]"):
        assert f"    {line}\n" in tempo, f"tempo: {line} missing"
    assert "      - tempo-data:/var/tempo\n" in tempo and "\n  tempo-data:\n" in OBS  # else every changed file would empty it
    # Everything it writes has to lie in that volume: the rest of the container can't be written
    assert set(re.findall(r"^ +path: (\S+)", TEMPO, re.MULTILINE)) == {"/var/tempo/wal", "/var/tempo/blocks"}


def test_the_traces_are_kept_for_a_week_and_can_t_fill_the_memory():
    # Two programs in one: the scheduler decides which blocks are too old, the worker deletes them. Tempo knows no limit by size
    assert re.findall(r"^ +block_retention: (\S+)", TEMPO, re.MULTILINE) == ["168h", "168h"]
    assert "backend_scheduler:" in TEMPO and "backend_worker:" in TEMPO
    assert re.search(r"^  automemlimit_enabled: true\b", TEMPO, re.MULTILINE), "Go would not know the container's limit"
    limit = int(re.search(r"^    mem_limit: (\d+)m$", services(OBS)["tempo"], re.MULTILINE).group(1)) * 1024**2
    waiting = int(re.search(r"^  max_live_traces_bytes: (\d+)", TEMPO, re.MULTILINE).group(1))
    assert waiting <= limit / 4, "traces that are still arriving may take up to this much memory"


def test_the_trace_store_reports_nothing_outside_and_takes_traces_one_way_only():
    assert re.search(r"^usage_report:\n  reporting_enabled: false\b", TEMPO, re.MULTILINE)
    receivers = re.search(r"^  receivers:\n((?:    .*\n)+)", TEMPO, re.MULTILINE).group(1)
    assert re.findall(r"^ +endpoint: (\S+)", receivers, re.MULTILINE) == ["0.0.0.0:4318"] and "grpc" not in receivers


def test_grafana_listens_on_localhost_only():
    # On the server's own network no port mapping keeps it there: Grafana's listen address is the only thing that does
    grafana = services(OBS)["grafana"]
    assert "    network_mode: host\n" in grafana and "ports:" not in grafana
    assert "      GF_SERVER_HTTP_ADDR: 127.0.0.1\n" in grafana
    assert '      GF_SERVER_HTTP_PORT: "${grafana_port}"\n' in grafana


def test_only_grafana_gets_the_monitoring_server_s_credentials():
    # A container on the server's own network reaches the instance's metadata, and with it the role's credentials;
    # the others stay on the compose network, which the metadata service does not answer (hop limit 1)
    for name, block in services(OBS).items():
        assert ("network_mode:" in block) == (name == "grafana"), f"{name}: its network changed"


def test_grafana_s_plugins_do_not_change_by_themselves():
    # Left on, a start can bring other plugins than the pinned image had: the dashboards were written for those
    assert '      GF_PLUGINS_PREINSTALL_AUTO_UPDATE: "false"\n' in services(OBS)["grafana"]


def test_the_collector_opens_no_port():
    alloy = services(APP)["alloy"]
    assert "ports:" not in alloy
    assert "--server.http.listen-addr=127.0.0.1:" in alloy  # host network: its status page must stay on localhost


def test_the_background_traffic_opens_no_port_and_reports_nothing_outside():
    traffic = services(APP)["traffic"]
    assert "ports:" not in traffic and "--address" not in traffic  # host network: k6's own API stays off
    assert 'K6_NO_USAGE_REPORT: "true"' in traffic
    assert "--out, opentelemetry" in traffic and "K6_OTEL_HTTP_EXPORTER_ENDPOINT: ${otlp_endpoint}" in traffic
    assert "./loadgen:/loadgen:ro" in traffic


def test_the_database_exporter_opens_no_port_and_reads_its_password_from_a_file():
    exporter = services(OBS)["postgres-exporter"]
    assert "ports:" not in exporter  # Prometheus scrapes it inside the project's network
    assert "      - --datasource.pass-file=/run/secrets/db-password\n" in exporter
    assert "      - ${login_dir}/password:/run/secrets/db-password:ro\n" in exporter
    # Not as a setting: a container's environment is shown by docker inspect and kept in the compose file
    assert "DATA_SOURCE_PASS:" not in exporter and "DATA_SOURCE_NAME:" not in exporter
    for line in ("read_only: true", "cap_drop: [ALL]", "security_opt: [no-new-privileges:true]"):
        assert f"    {line}\n" in exporter, f"exporter: {line} missing"


def test_the_database_exporter_starts_only_once_its_login_is_ready():
    # Without its password the exporter stops at once, and install.sh fails the apply: it waits in a profile that
    # scripts/database_login.sh switches on
    assert "    profiles: [database]\n" in services(OBS)["postgres-exporter"]
    script = (ROOT / "terraform/modules/observability/scripts/database_login.sh").read_text(encoding="utf-8")
    assert "export COMPOSE_PROFILES=database" in script
    assert all("profiles:" not in block for name, block in services(OBS).items() if name != "postgres-exporter")


def test_prometheus_scrapes_the_database_exporter_by_its_name():
    prometheus = (FILES / "obs/prometheus.yml").read_text(encoding="utf-8")
    job = prometheus.split("  - job_name: postgres\n", 1)[1]
    assert 'targets: ["postgres-exporter:9187"]' in job
    interval = int(re.search(r"scrape_interval: (\d+)s", job).group(1))
    assert interval >= 30, "every scrape logs in to the database anew: not more often than every 30 s"


def test_prometheus_accepts_remote_write_and_keeps_its_disk_share():
    prometheus = services(OBS)["prometheus"]
    assert "--web.enable-remote-write-receiver" in prometheus  # Alloy pushes, nothing is scraped across servers
    assert "--web.enable-otlp-receiver" in prometheus  # k6 pushes OpenTelemetry metrics
    assert "      - --enable-feature=exemplar-storage" in prometheus  # else it drops the trace IDs of the durations without a word
    assert re.search(r"--storage\.tsdb\.retention\.size=\d+GB", prometheus)


def jobs_that_exist() -> set[str]:
    """Values of the job label that really arrive in Prometheus."""
    jobs = set(re.findall(r"job_name: (\S+)", (FILES / "obs/prometheus.yml").read_text(encoding="utf-8")))
    alloy = (FILES / "app/config.alloy").read_text(encoding="utf-8")
    for block in re.findall(r'^prometheus\.scrape "[^"]+" \{\n(.*?)^\}', alloy, re.MULTILINE | re.DOTALL):
        # An exporter's targets carry their own job label ("integrations/..."): job_name does not replace it
        if "prometheus.exporter." not in block:
            jobs.update(re.findall(r'job_name\s*=\s*"([^"]+)"', block))
    for rule in re.findall(r"rule \{(.*?)\}", alloy, re.DOTALL):
        if re.search(r'target_label\s*=\s*"job"', rule):
            jobs.update(re.findall(r'replacement\s*=\s*"([^"]+)"', rule))
    return jobs


DASHBOARDS = {path.name: json.loads(path.read_text(encoding="utf-8")) for path in sorted((FILES / "obs/grafana").glob("*.json"))}


def datasources() -> dict[str, str]:
    """The provisioned data sources: the text of each one, by its uid."""
    text = re.sub(r"^ *#.*\n", "", (FILES / "obs/grafana/datasources.yaml").read_text(encoding="utf-8"), flags=re.MULTILINE)
    blocks = re.split(r"^  - name: ", text, flags=re.MULTILINE)[1:]
    return {re.search(r"^    uid: (\S+)$", block, re.MULTILINE).group(1): block for block in blocks}


def panels(dashboard: dict) -> list[dict]:
    """The panels that show data (a row is only a heading)."""
    return [panel for panel in dashboard["panels"] if panel["type"] != "row"]


MIXED = {"type": "datasource", "uid": "-- Mixed --"}  # Grafana's word for a panel whose queries name their own sources


def source(panel: dict, target: dict) -> dict:
    """The data source that answers a query: the panel's, or its own in a mixed panel."""
    return target["datasource"] if panel["datasource"] == MIXED else panel["datasource"]


def queries(kind: str):
    """Every query of the dashboards that goes to the given data source: file, panel title, query."""
    for name, dashboard in DASHBOARDS.items():
        for panel in panels(dashboard):
            for target in panel["targets"]:
                if source(panel, target)["uid"] == kind:
                    yield name, panel["title"], target


def test_dashboards_filter_only_on_jobs_that_exist():
    jobs = jobs_that_exist()
    for name, title, target in queries("prometheus"):
        for job in re.findall(r'job="([^"]+)"', target["expr"]):
            assert job in jobs, f"{name}, {title}: no job {job!r} arrives (jobs: {sorted(jobs)})"


def test_dashboards_use_the_provisioned_datasources():
    known = datasources()
    for name, dashboard in DASHBOARDS.items():
        for panel in panels(dashboard):
            assert panel["targets"], f"{name}: {panel['title']} asks for nothing"
            for target in panel["targets"]:
                asked = source(panel, target)
                assert asked["uid"] in known, f"{name}: {panel['title']}"
                assert f"    type: {asked['type']}\n" in known[asked["uid"]], f"{name}: {panel['title']}"
                # Grafana follows the query's own source; one that differs from the panel's would escape these tests
                assert target.get("datasource", asked) == asked, f"{name}: {panel['title']}"


def test_dashboards_use_the_app_s_metrics():
    source = (ROOT / "app/shop/observe.py").read_text(encoding="utf-8") + (ROOT / "app/shop/database.py").read_text(encoding="utf-8")
    defined = set(re.findall(r'(?:Counter|Histogram|Gauge|GaugeMetricFamily)\(\s*"([a-z_]+)"', source))
    assert {"shop_errors", "shop_database_up"} <= defined, "the app's metrics were not found in its code"
    for name, title, target in queries("prometheus"):
        outside_values = re.sub(r'"[^"]*"', '""', target["expr"])  # a label value such as rolname "shop_owner" is no metric
        for metric in re.findall(r"\b(shop_[a-z_]+)", outside_values):
            base = re.sub(r"_(total|bucket|sum|count)$", "", metric)
            assert base in defined, f"{name}, {title}: {metric} is not a metric of the app"


# --- From a chart or a table to one request -------------------------------------------------

OBSERVE = (ROOT / "app/shop/observe.py").read_text(encoding="utf-8")


def variables(dashboard: dict) -> set[str]:
    """The fields at the top of a dashboard."""
    return {variable["name"] for variable in dashboard.get("templating", {}).get("list", [])}


def links(part) -> list[str]:
    """Every address that a click leads to, anywhere in a dashboard."""
    if isinstance(part, dict):
        return [value for key, value in part.items() if key == "url"] + [url for value in part.values() for url in links(value)]
    return [url for value in part for url in links(value)] if isinstance(part, list) else []


def dots() -> tuple[str, str]:
    """What the dots on a chart are called, and where a click on one leads: as Grafana has it after reading the file."""
    found = re.search(r'exemplarTraceIdDestinations:\n +- name: (\S+).*\n +url: "(.+)"\n', datasources()["prometheus"])
    parts = found.group(2).replace(r"\x24", "$").split("$$")
    assert not any("$" in part for part in parts), "Grafana takes a single $ for a value of its own, and leaves nothing for the chart"
    return found.group(1), "$".join(parts)


def test_every_link_opens_an_existing_dashboard_with_its_fields_filled_in():
    known = {dashboard["uid"]: dashboard for dashboard in DASHBOARDS.values()}
    to_a_request = {name: links(dashboard) for name, dashboard in DASHBOARDS.items() if links(dashboard)} | {"dots": [dots()[1]]}
    assert set(to_a_request) == {"errors.json", "request.json", "dots"}
    for name, urls in to_a_request.items():
        for url in urls:
            uid, asked = re.fullmatch(r"/d/([a-z]+)\?(.+)", url).groups()
            filled = set(re.findall(r"var-([a-z_]+)=", asked)) | set(re.findall(r"\$\{([a-z_]+):queryparam\}", asked))
            assert "request_id" in filled <= variables(known[uid]), f"{name}: {url}"
            assert asked.endswith("&${__url_time_range}"), f"{name}: the log lines of the request would be searched in another time"
    # Terraform fills in every ${...} of this file, and Grafana every $...: neither may find the chart's own places there
    assert "${__" not in datasources()["prometheus"]


def test_the_dots_are_the_traces_that_the_app_names():
    assert f'exemplar = {{"{dots()[0]}": trace_id}}' in OBSERVE
    marked = {}
    for name, dashboard in DASHBOARDS.items():
        for panel in panels(dashboard):
            for number, target in enumerate(panel["targets"]):
                if target.get("exemplar"):
                    # Grafana asks for a metric's dots with the first query of a chart that uses it, and forgets a later one
                    assert (panel["type"], number) == ("timeseries", 0), f"{name}, {panel['title']}"
                    marked[panel["title"]] = set(re.findall(r"\b(shop_[a-z_]+)", target["expr"]))
    assert len(marked) == 2 and set.union(*marked.values()) == {"shop_http_request_duration_seconds_bucket"}


def test_every_field_that_a_dashboard_uses_is_there():
    # Grafana shows an unknown one as it is written: a search for "$request_id" finds nothing
    for name, dashboard in DASHBOARDS.items():
        used = set(re.findall(r"\$\{?([a-z][a-z_]*)", json.dumps(dashboard["panels"]))) - {"db_resource_id"}  # Terraform fills that in
        assert used == variables(dashboard), f"{name}: uses {sorted(used)}, has {sorted(variables(dashboard))}"


def test_the_questions_about_requests_use_what_the_app_sends():
    # An attribute that no request has is no error: Tempo finds nothing, and an empty panel looks like a quiet shop
    traces = (ROOT / "app/shop/traces.py").read_text(encoding="utf-8")
    sent = set(re.findall(r'"((?:http|error)\.[a-z_.]+)"', OBSERVE))
    assert {"http.route", "http.response.status_code"} <= sent
    asked = [(title, target) for name, title, target in queries("tempo") if target["queryType"] == "traceql"]
    assert len(asked) == 3
    for title, target in asked:
        query = target["query"]
        assert '{ resource.service.name = "shop" && kind ' in query and '"service.name": "shop"' in traces, title
        assert set(re.findall(r"span\.([a-z_.]+)", query)) <= sent, title
        # A search ends at its limit; a chart gets one value a minute, whatever time is chosen
        assert target.get("limit", 100) <= 50 if "tableType" in target else target["step"] == "1m", title
    # The list of routes leaves out the requests without a trace
    (untraced,) = re.findall(r"^UNTRACED = \((.+)\)$", OBSERVE, re.MULTILINE)
    (routes,) = [variable for variable in DASHBOARDS["request.json"]["templating"]["list"] if variable["name"] == "route"]
    assert set(re.search(r'route!~"([^"]+)"', routes["query"]["query"]).group(1).split("|")) == set(re.findall(r'"([^"]+)"', untraced))


def test_the_table_of_requests_formats_and_sorts_columns_that_it_has():
    (table,) = [panel for panel in panels(DASHBOARDS["request.json"]) if panel["type"] == "table"]
    columns = table["transformations"][0]["options"]
    named = set(columns["renameByName"].values())
    assert {override["matcher"]["options"] for override in table["fieldConfig"]["overrides"]} <= named
    assert {column["displayName"] for column in table["options"]["sortBy"]} <= named
    # The link reads the trace's ID from a column that Grafana hides; a removed one it could not read
    assert "${__data.fields.traceIdHidden}" in links(table["fieldConfig"])[0] and "traceIdHidden" not in columns["excludeByName"]


# --- CloudWatch ----------------------------------------------------------------------------


def test_grafana_s_datasources_hold_no_key_and_are_fixed():
    known = datasources()
    assert set(known) == {"prometheus", "cloudwatch", "database", "tempo"}
    assert all("    editable: false\n" in block for block in known.values())
    # Grafana is not on the compose network, where Prometheus has a name: it uses the port on the server itself
    assert "    url: http://127.0.0.1:${prometheus_port}\n" in known["prometheus"]
    port = re.search(r'- "(127\.0\.0\.1:\d+):3200"', services(OBS)["tempo"]).group(1)
    assert f"    url: http://{port}\n" in known["tempo"] and re.search(r"^  http_listen_port: 3200\b", TEMPO, re.MULTILINE)
    # "default": the server's role, whose credentials change by themselves. No key may ever be written here
    assert "      authType: default\n" in known["cloudwatch"] and "      defaultRegion: ${region}\n" in known["cloudwatch"]
    for name in ("prometheus", "cloudwatch", "tempo"):
        for word in ("secureJsonData", "accessKey", "secretKey", "assumeRoleArn", "password"):
            assert word.lower() not in known[name].lower(), f"{name}: {word}"


def test_grafana_s_database_login_comes_from_files_and_checks_the_server():
    source = datasources()["database"]
    assert re.findall(r"^    secureJsonData:\n((?:      .*\n)+)", source, re.MULTILINE) == ["      password: $__file{/run/secrets/db-password}\n"]
    assert "    url: $__file{/run/secrets/db-address}\n" in source and "    user: ${monitor_login}\n" in source
    assert re.search(r"^      sslmode: verify-full\b", source, re.MULTILINE), "the password would go to any server that answers"
    # Grafana does not start when one of these files is missing: every one it reads has to be put into its container
    read = set(re.findall(r"\$__file\{([^}]+)\}", source)) | set(re.findall(r"sslRootCertFile: (\S+)", source))
    mounted = dict(re.findall(r"- \$\{login_dir\}/(\S+):(/run/secrets/\S+):ro\n", services(OBS)["grafana"]))
    assert set(mounted.values()) == read
    script = (ROOT / "terraform/modules/observability/scripts/database_login.sh").read_text(encoding="utf-8")
    assert f"for file in {' '.join(sorted(mounted, key=['grafana-password', 'grafana-address', 'rds-ca.pem'].index))}; do" in script


def test_panels_format_only_columns_their_statement_returns():
    # A unit for a misspelt column is ignored without a word: 1073741824 instead of 1 GiB
    asked = list(queries("database"))
    assert len({name for name, _, _ in asked}) == 2, "queries.json and storage.json ask the database"
    for name, dashboard in DASHBOARDS.items():
        for panel in panels(dashboard):
            if panel["datasource"]["uid"] == "database":
                returned = set(re.findall(r' as "([^"]+)"', panel["targets"][0]["rawSql"]))
                for override in panel["fieldConfig"]["overrides"]:
                    assert override["matcher"]["options"] in returned, f"{name}, {panel['title']}: no column {override['matcher']['options']!r}"


# What RDS reports for this instance (aws cloudwatch list-metrics). A wrong name gives an empty panel, not an error
RDS_METRICS = {
    "CPUUtilization", "CPUCreditBalance", "CPUCreditUsage", "CPUSurplusCreditBalance", "CPUSurplusCreditsCharged",
    "FreeableMemory", "SwapUsage", "FreeStorageSpace", "DatabaseConnections", "DiskQueueDepth",
    "EBSByteBalance%", "EBSIOBalance%", "ReadThroughput", "WriteThroughput", "ReadIOPS", "WriteIOPS", "ReadLatency", "WriteLatency",
}  # fmt: skip


def test_cloudwatch_metrics_are_those_of_the_database_instance():
    main = (ROOT / "terraform/modules/rds-postgres/main.tf").read_text(encoding="utf-8")
    assert 'identifier  = "${var.name_prefix}-db"' in main
    metrics = [query for query in queries("cloudwatch") if query[2]["queryMode"] == "Metrics" and query[2]["metricEditorMode"] == 0]
    assert metrics, "no dashboard shows the database instance"
    for name, title, target in metrics:
        where = f"{name}, {title}"
        assert target["namespace"] == "AWS/RDS" and target["region"] == "default", where
        assert target["dimensions"] == {"DBInstanceIdentifier": "aws-datasite-db"} and target["matchExact"] is True, where
        assert target["metricName"] in RDS_METRICS, f"{where}: RDS has no metric {target['metricName']}"
        assert target["statistic"] in ("Average", "Minimum", "Maximum", "Sum"), where
        assert int(target["period"]) >= 60, f"{where}: RDS reports once a minute at most"


# What Performance Insights measures in the instance's operating system (aws pi list-available-resource-metrics)
OS_METRICS = {"os.swap.in", "os.swap.out"} | {f"os.cpuUtilization.{use}" for use in ("wait", "system", "user", "nice", "steal", "irq", "idle", "total")}


def test_operating_system_metrics_are_asked_for_the_database_that_terraform_finds():
    # CloudWatch takes these from Performance Insights, with an expression; its editor mode is 1 ("code")
    # (the Servers dashboard's expressions search our own figures: test_server_metrics.py)
    expressions = [q for q in queries("cloudwatch") if q[2]["queryMode"] == "Metrics" and q[2]["metricEditorMode"] == 1 and q[0] != "host.json"]
    assert {"os.swap.in", "os.swap.out", "os.cpuUtilization.wait"} <= {t["expression"].split("'")[-2].removesuffix(".avg") for _, _, t in expressions}
    for name, title, target in expressions:
        where = f"{name}, {title}"
        # The ID changes with a recreated database: never written here, the module fills it in
        asked = re.fullmatch(r"DB_PERF_INSIGHTS\('RDS', '\$\{db_resource_id\}', '(os\.[A-Za-z.]+)\.avg'\)", target["expression"])
        assert asked, f"{where}: {target['expression']}"
        assert asked.group(1) in OS_METRICS, f"{where}: Performance Insights has no metric {asked.group(1)}"
        assert target["metricQueryType"] == 0 and target["region"] == "default" and target["statistic"], where
        # The function refuses every other length; "auto" would take 900 for a week
        assert target["period"] in ("60", "300", "3600", "86400"), f"{where}: period {target['period']!r}"


def test_a_dashboard_that_queries_cloudwatch_does_not_refresh_all_day():
    # Every metric request and every log search costs money, and an open browser tab repeats them
    for name, dashboard in DASHBOARDS.items():
        modes = {t["queryMode"] for p in panels(dashboard) for t in p["targets"] if source(p, t)["uid"] == "cloudwatch"}
        if "Logs" in modes:
            assert dashboard["refresh"] == "", f"{name}: log searches must only run when somebody opens or reloads it"
        elif modes:
            number, unit = re.fullmatch(r"(\d+)(s|m|h)", dashboard["refresh"]).groups()
            assert int(number) * {"s": 1, "m": 60, "h": 3600}[unit] >= 300, f"{name}: not more often than every 5 minutes"
    assert {"database.json", "host.json", "errors.json", "request.json"} <= {name for name, _, _ in queries("cloudwatch")}


def test_the_servers_dashboard_shows_all_three_servers():
    # The app server's figures come from Prometheus, the other two's from CloudWatch: one line each, with the server's name
    shown = panels(DASHBOARDS["host.json"])[:5]
    assert [panel["title"] for panel in shown] == ["CPU busy", "Memory in use", "Disk / in use", "Network in", "Network out"]
    for panel in shown:
        assert panel["datasource"] == MIXED, panel["title"]
        app, others = panel["targets"]
        assert (app["datasource"]["uid"], others["datasource"]["uid"]) == ("prometheus", "cloudwatch"), panel["title"]
        assert app["legendFormat"] == "{{host}}" and others["label"] == "${PROP('Dim.Server')}", panel["title"]
        # A query without its settings for the editor mode is taken for another kind and stays empty
        assert (others["queryMode"], others["metricQueryType"], others["metricEditorMode"]) == ("Metrics", 0, 1), panel["title"]
        assert others["region"] == "default", panel["title"]


def test_every_changed_document_gets_a_new_association():
    # wait_for_success_timeout_seconds only works on create: an updated association returns at once with the old status
    main = (ROOT / "terraform/modules/observability/main.tf").read_text(encoding="utf-8")
    for name in ("stack", "server_metrics"):
        association = main.split(f'resource "aws_ssm_association" "{name}" {{', 1)[1].split("\n}\n", 1)[0]
        assert "wait_for_success_timeout_seconds" in association
        assert re.search(rf"replace_triggered_by = \[aws_ssm_document\.{name}\[each\.key\]\.content\]", association)


def test_panels_of_a_dashboard_do_not_cover_each_other():
    for name, dashboard in DASHBOARDS.items():
        assert len({panel["id"] for panel in dashboard["panels"]}) == len(dashboard["panels"]), f"{name}: a panel's ID is used twice"
        taken = {}
        for panel in dashboard["panels"]:
            place = panel["gridPos"]
            assert place["x"] + place["w"] <= 24, f"{name}: {panel['title']} is wider than the page"
            for cell in ((x, y) for x in range(place["x"], place["x"] + place["w"]) for y in range(place["y"], place["y"] + place["h"])):
                assert cell not in taken, f"{name}: {panel['title']} covers {taken[cell]}"
                taken[cell] = panel["title"]


def test_every_dashboard_file_reaches_the_server():
    main = (ROOT / "terraform/modules/observability/main.tf").read_text(encoding="utf-8")
    shipped = set(re.findall(r'"grafana/dashboards/([a-z0-9_-]+\.json)"', main))
    assert {path.name for path in (FILES / "obs/grafana").glob("*.json")} == shipped
