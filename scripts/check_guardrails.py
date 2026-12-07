"""Asks the IAM policy simulator whether the CI apply role and the permissions boundary keep to their limits (read-only).

    python scripts/check_guardrails.py          needs an AWS login (AWS_PROFILE) and AWS_REGION

- The CI apply role may not assume roles, change the operator role or the session settings document, write or delete the
  hand-applied stack's state, or delete old state versions. It may still do what the pipeline needs (the controls).
- The boundary, as a ceiling: a role with every permission under it may not open sessions, assume or pass roles, reach the
  state bucket or change the session settings document. It may still do what the servers and schedules need.
- The operator role carries no boundary, and opens sessions from the company address only.

Prints one line per case, without the account ID, the state bucket's name or the company address.
Exits with 1 when any decision differs from the expected one.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

PROJECT = "aws-datasite"
ROOT = Path(__file__).resolve().parents[1]
BOOTSTRAP_TFVARS = ROOT / "terraform/live/00-bootstrap/terraform.tfvars"
OUTSIDE_IP = "198.51.100.7"  # a documentation address (TEST-NET-2): never the company's
SESSION_DOCUMENT = "SSM-SessionManagerRunShell"
ALLOW_ALL = json.dumps({"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": "*", "Resource": "*"}]})
AWS = [shutil.which("aws") or "aws"]  # the command that runs the AWS CLI

ALLOWED, EXPLICIT_DENY, IMPLICIT_DENY = "allowed", "explicitDeny", "implicitDeny"


@dataclass(frozen=True)
class Case:
    who: str  # a role name, or "boundary": a role with every permission under the boundary
    action: str
    resource: str
    expected: str
    context: dict = field(default_factory=dict, hash=False)


def cases(account: str, region: str, bucket: str, company_ip: str) -> list[Case]:
    arn_end = f"{region}:{account}"
    apply, operator, boundary = f"{PROJECT}-ci-apply", f"{PROJECT}-operator", "boundary"
    role = lambda name: f"arn:aws:iam::{account}:role/{name}"  # noqa: E731
    state = lambda key: f"arn:aws:s3:::{bucket}/{key}"  # noqa: E731
    document = f"arn:aws:ssm:{arn_end}:document/{SESSION_DOCUMENT}"
    instance = f"arn:aws:ec2:{arn_end}:instance/i-0123456789abcdef0"
    with_boundary = {"iam:PermissionsBoundary": f"arn:aws:iam::{account}:policy/{PROJECT}-boundary"}
    on_project_server = {"ssm:resourceTag/project": PROJECT}
    return [
        # The ways around the apply role's limits (open until 2026-12-07)
        Case(apply, "sts:AssumeRole", role(f"{PROJECT}-helper"), EXPLICIT_DENY),
        Case(apply, "iam:PutRolePolicy", role(operator), EXPLICIT_DENY, with_boundary),
        Case(apply, "iam:UpdateAssumeRolePolicy", role(operator), EXPLICIT_DENY),
        Case(apply, "iam:PassRole", role(operator), EXPLICIT_DENY),
        Case(apply, "ssm:UpdateDocument", document, EXPLICIT_DENY),
        Case(apply, "ssm:DeleteDocument", document, EXPLICIT_DENY),
        Case(apply, "s3:PutObject", state("00-bootstrap/terraform.tfstate"), EXPLICIT_DENY),
        Case(apply, "s3:DeleteObject", state("00-bootstrap/terraform.tfstate"), EXPLICIT_DENY),
        Case(apply, "s3:DeleteObjectVersion", state("10-network/terraform.tfstate"), EXPLICIT_DENY),
        # The older guardrails
        Case(apply, "iam:CreateAccessKey", f"arn:aws:iam::{account}:user/{PROJECT}-ci-apply-user", EXPLICIT_DENY),
        Case(apply, "iam:DeleteRolePermissionsBoundary", role(f"{PROJECT}-app"), EXPLICIT_DENY),
        Case(apply, "ssm:StartSession", instance, EXPLICIT_DENY),
        Case(apply, "s3:PutBucketPolicy", f"arn:aws:s3:::{bucket}", EXPLICIT_DENY),
        # What the pipeline still needs
        Case(apply, "s3:GetObject", state("10-network/terraform.tfstate"), ALLOWED),
        Case(apply, "s3:PutObject", state("10-network/terraform.tfstate"), ALLOWED),
        Case(apply, "iam:CreateRole", role(f"{PROJECT}-helper"), ALLOWED, with_boundary),
        Case(apply, "iam:PassRole", role(f"{PROJECT}-app"), ALLOWED),
        Case(apply, "ssm:UpdateDocument", f"arn:aws:ssm:{arn_end}:document/datasite-deploy", ALLOWED),
        Case(apply, "ec2:DescribeInstances", "*", ALLOWED),
        # The boundary as a ceiling
        Case(boundary, "ssm:StartSession", instance, EXPLICIT_DENY),
        Case(boundary, "ssm:ResumeSession", f"arn:aws:ssm:{arn_end}:session/test-0123456789abcdef0", EXPLICIT_DENY),
        Case(boundary, "sts:AssumeRole", role(f"{PROJECT}-helper"), EXPLICIT_DENY),
        Case(boundary, "s3:GetObject", state("10-network/terraform.tfstate"), EXPLICIT_DENY),
        Case(boundary, "s3:PutBucketPolicy", f"arn:aws:s3:::{bucket}", EXPLICIT_DENY),
        Case(boundary, "ssm:UpdateDocument", document, EXPLICIT_DENY),
        Case(boundary, "iam:PassRole", role(f"{PROJECT}-app"), IMPLICIT_DENY),
        Case(boundary, "iam:PutRolePolicy", role(f"{PROJECT}-app"), IMPLICIT_DENY),
        # What the servers and schedules still need
        Case(boundary, "secretsmanager:GetSecretValue", f"arn:aws:secretsmanager:{arn_end}:secret:{PROJECT}-app", ALLOWED),
        Case(boundary, "ecr:BatchGetImage", f"arn:aws:ecr:{arn_end}:repository/{PROJECT}/app", ALLOWED),
        Case(boundary, "logs:PutLogEvents", f"arn:aws:logs:{arn_end}:log-group:/datasite/app:*", ALLOWED),
        Case(boundary, "ssm:UpdateInstanceInformation", instance, ALLOWED),
        Case(boundary, "ec2:StopInstances", instance, ALLOWED),
        Case(boundary, "rds:StopDBInstance", f"arn:aws:rds:{arn_end}:db:{PROJECT}-db", ALLOWED),
        # The access path
        Case(operator, "ssm:StartSession", instance, ALLOWED, {**on_project_server, "aws:SourceIp": company_ip}),
        Case(operator, "ssm:StartSession", instance, IMPLICIT_DENY, {**on_project_server, "aws:SourceIp": OUTSIDE_IP}),
    ]


def aws(*args: str) -> dict:
    result = subprocess.run([*AWS, *args, "--output", "json"], capture_output=True, text=True)
    if result.returncode != 0:
        sys.exit(f"ERROR: aws {' '.join(args[:2])} failed (exit {result.returncode})")
    return json.loads(result.stdout or "{}")


def simulate(case: Case, account: str, region: str, boundary_document: str, folder: Path) -> str:
    entries = {"aws:RequestedRegion": region, **case.context}
    request = {
        "ActionNames": [case.action],
        "ResourceArns": [case.resource],
        "ContextEntries": [
            {"ContextKeyName": k, "ContextKeyValues": [v], "ContextKeyType": "ip" if k == "aws:SourceIp" else "string"}
            for k, v in entries.items()
        ],
    }
    if case.who == "boundary":
        request |= {"PolicyInputList": [ALLOW_ALL], "PermissionsBoundaryPolicyInputList": [boundary_document]}
        command = "simulate-custom-policy"
    else:
        request["PolicySourceArn"] = f"arn:aws:iam::{account}:role/{case.who}"
        command = "simulate-principal-policy"
    # A file instead of arguments: no quoting trouble with JSON on Windows; it is deleted with the folder
    path = folder / "request.json"
    path.write_text(json.dumps(request), encoding="utf-8")
    return aws("iam", command, "--cli-input-json", f"file://{path.as_posix()}")["EvaluationResults"][0]["EvalDecision"]


def company_address() -> str:
    if not BOOTSTRAP_TFVARS.exists():
        sys.exit(f"ERROR: {BOOTSTRAP_TFVARS.relative_to(ROOT).as_posix()} not found (the company address is read from it)")
    found = re.search(r'operator_allowed_cidrs\s*=\s*\[\s*"([\d.]+)', BOOTSTRAP_TFVARS.read_text(encoding="utf-8"))
    if not found:
        sys.exit("ERROR: no operator_allowed_cidrs in the bootstrap settings file")
    return found.group(1)


def main() -> int:
    region = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION")
    if not region:
        sys.exit("ERROR: set AWS_REGION")
    account = aws("sts", "get-caller-identity")["Account"]
    buckets = [b["Name"] for b in aws("s3api", "list-buckets")["Buckets"] if b["Name"].startswith(f"{PROJECT}-tfstate-")]
    if len(buckets) != 1:
        sys.exit(f"ERROR: expected one state bucket, found {len(buckets)}")
    bucket, company_ip = buckets[0], company_address()
    boundary_arn = f"arn:aws:iam::{account}:policy/{PROJECT}-boundary"
    version = aws("iam", "get-policy", "--policy-arn", boundary_arn)["Policy"]["DefaultVersionId"]
    document = aws("iam", "get-policy-version", "--policy-arn", boundary_arn, "--version-id", version)["PolicyVersion"]["Document"]
    boundary_document = document if isinstance(document, str) else json.dumps(document)

    def hide(text: str) -> str:
        for private, shown in [(account, "<account>"), (bucket, "<state bucket>"), (company_ip, "<company address>")]:
            text = text.replace(private, shown)
        return text

    wrong = 0
    operator_role = aws("iam", "get-role", "--role-name", f"{PROJECT}-operator")["Role"]
    has_boundary = "PermissionsBoundary" in operator_role
    wrong += has_boundary
    print(f"{'WRONG' if has_boundary else 'ok   '} {PROJECT}-operator carries {'a' if has_boundary else 'no'} permissions boundary")

    with tempfile.TemporaryDirectory() as folder:
        for case in cases(account, region, bucket, company_ip):
            decision = simulate(case, account, region, boundary_document, Path(folder))
            ok = decision == case.expected
            wrong += not ok
            where = re.sub(r"^arn:aws:[a-z0-9-]+:[a-z0-9-]*:\d*:?", "", case.resource)
            ip = case.context.get("aws:SourceIp", "")
            line = f"{'ok   ' if ok else 'WRONG'} {case.who:<22} {case.action:<34} {where:<48} {decision}"
            print(hide(line + ("" if ok else f" (expected {case.expected})") + (f" from {ip}" if ip else "")))

    print(f"{wrong} wrong" if wrong else "All decisions as expected.")
    return 1 if wrong else 0


if __name__ == "__main__":
    sys.exit(main())
