"""The guardrail check with a stand-in for the AWS CLI: it must fail when AWS decides differently, and print nothing private.

What AWS really decides is seen only when the script runs against the account (before and after an apply).
"""

import json
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import check_guardrails as check  # noqa: E402

ACCOUNT, REGION, BUCKET, COMPANY_IP = "123456789012", "eu-north-1", "aws-datasite-tfstate-abc123", "203.0.113.10"

# Answers like the AWS CLI; a simulation is answered from answers.json, keyed by who|action|resource|address
STAND_IN = r"""
import json, os, sys
args, fake = sys.argv[1:], os.environ["FAKE"]
if args[:2] == ["sts", "get-caller-identity"]:
    print(json.dumps({"Account": "123456789012"}))
elif args[:2] == ["s3api", "list-buckets"]:
    print(json.dumps({"Buckets": [{"Name": "other-bucket"}, {"Name": "aws-datasite-tfstate-abc123"}]}))
elif args[:2] == ["iam", "get-policy"]:
    print(json.dumps({"Policy": {"DefaultVersionId": "v7"}}))
elif args[:2] == ["iam", "get-policy-version"]:
    print(json.dumps({"PolicyVersion": {"Document": {"Version": "2012-10-17", "Statement": []}}}))
elif args[:2] == ["iam", "get-role"]:
    role = {"RoleName": args[3]}
    if os.environ.get("FAKE_OPERATOR_BOUNDARY"):
        role["PermissionsBoundary"] = {"PermissionsBoundaryArn": "arn:aws:iam::123456789012:policy/aws-datasite-boundary"}
    print(json.dumps({"Role": role}))
elif args[:2] in (["iam", "simulate-principal-policy"], ["iam", "simulate-custom-policy"]):
    request = json.load(open(args[args.index("--cli-input-json") + 1][len("file://"):]))
    who = request["PolicySourceArn"].rsplit("/", 1)[1] if args[1] == "simulate-principal-policy" else "boundary"
    ip = [e["ContextKeyValues"][0] for e in request["ContextEntries"] if e["ContextKeyName"] == "aws:SourceIp"]
    key = "|".join([who, request["ActionNames"][0], request["ResourceArns"][0], *ip])
    print(json.dumps({"EvaluationResults": [{"EvalDecision": json.load(open(os.path.join(fake, "answers.json")))[key]}]}))
else:
    sys.exit(9)
"""


def key(case: check.Case) -> str:
    return "|".join([case.who, case.action, case.resource, *[case.context[k] for k in ["aws:SourceIp"] if k in case.context]])


@pytest.fixture
def fake(tmp_path, monkeypatch):
    (tmp_path / "aws_stand_in.py").write_text(STAND_IN, newline="\n")
    (tmp_path / "terraform.tfvars").write_text(f'alert_email = "x@example.com"\noperator_allowed_cidrs = ["{COMPANY_IP}/32"]\n')
    monkeypatch.setenv("FAKE", str(tmp_path))
    monkeypatch.setenv("AWS_REGION", REGION)
    monkeypatch.delenv("FAKE_OPERATOR_BOUNDARY", raising=False)
    monkeypatch.setattr(check, "AWS", [sys.executable, str(tmp_path / "aws_stand_in.py")])
    monkeypatch.setattr(check, "BOOTSTRAP_TFVARS", tmp_path / "terraform.tfvars")
    return tmp_path


def answer(fake: Path, change: tuple[str, str, str, str] | None = None, address: str = "") -> None:
    """AWS answers as expected, except for the one case (who, action, end of resource, decision) from an address."""
    answers = {key(c): c.expected for c in check.cases(ACCOUNT, REGION, BUCKET, COMPANY_IP)}
    if change:
        who, action, end, decision = change
        matches = [k for k in answers if k.split("|")[:2] == [who, action] and k.split("|")[2].endswith(end)
                   and k.split("|")[3:] == ([address] if address else [])]
        assert len(matches) == 1, matches
        answers[matches[0]] = decision
    (fake / "answers.json").write_text(json.dumps(answers))


def run(capsys) -> tuple[int, str]:
    code = check.main()
    return code, capsys.readouterr().out


def test_all_as_expected_passes_and_prints_nothing_private(fake, capsys):
    answer(fake)
    code, out = run(capsys)
    assert code == 0, out
    assert "All decisions as expected." in out
    for private in [ACCOUNT, BUCKET, COMPANY_IP]:
        assert private not in out


def test_an_apply_role_that_may_assume_roles_fails(fake, capsys):
    answer(fake, ("aws-datasite-ci-apply", "sts:AssumeRole", "role/aws-datasite-helper", "allowed"))
    code, out = run(capsys)
    assert code == 1
    assert "WRONG aws-datasite-ci-apply" in out and "sts:AssumeRole" in out
    assert ACCOUNT not in out


def test_a_deny_by_omission_is_not_enough_where_an_explicit_deny_is_expected(fake, capsys):
    answer(fake, ("aws-datasite-ci-apply", "s3:PutObject", "/00-bootstrap/terraform.tfstate", "implicitDeny"))
    code, out = run(capsys)
    assert code == 1
    assert re.search(r"WRONG aws-datasite-ci-apply +s3:PutObject +<state bucket>/00-bootstrap/terraform.tfstate +implicitDeny", out)


def test_a_server_that_can_no_longer_read_its_secret_fails(fake, capsys):
    answer(fake, ("boundary", "secretsmanager:GetSecretValue", "secret:aws-datasite-app", "explicitDeny"))
    code, out = run(capsys)
    assert code == 1
    assert "WRONG boundary" in out


def test_an_operator_role_with_a_boundary_fails(fake, capsys, monkeypatch):
    answer(fake)
    monkeypatch.setenv("FAKE_OPERATOR_BOUNDARY", "1")
    code, out = run(capsys)
    assert code == 1
    assert "WRONG aws-datasite-operator carries a permissions boundary" in out


def test_the_company_address_is_hidden_in_a_wrong_line(fake, capsys):
    answer(fake, ("aws-datasite-operator", "ssm:StartSession", "instance/i-0123456789abcdef0", "implicitDeny"), COMPANY_IP)
    code, out = run(capsys)
    assert code == 1
    assert "from <company address>" in out
    assert COMPANY_IP not in out


def test_it_checks_the_ways_around_and_what_the_servers_need():
    """Weakening the list is a change to this test too: the cases that closed problem 1, and the servers' needs."""
    listed = {(c.who, c.action, c.expected) for c in check.cases(ACCOUNT, REGION, BUCKET, COMPANY_IP)}
    for case in [
        ("aws-datasite-ci-apply", "sts:AssumeRole", "explicitDeny"),
        ("aws-datasite-ci-apply", "iam:PutRolePolicy", "explicitDeny"),
        ("aws-datasite-ci-apply", "iam:UpdateAssumeRolePolicy", "explicitDeny"),
        ("aws-datasite-ci-apply", "ssm:UpdateDocument", "explicitDeny"),
        ("aws-datasite-ci-apply", "s3:DeleteObjectVersion", "explicitDeny"),
        ("boundary", "ssm:StartSession", "explicitDeny"),
        ("boundary", "sts:AssumeRole", "explicitDeny"),
        ("boundary", "iam:PassRole", "implicitDeny"),
        ("boundary", "secretsmanager:GetSecretValue", "allowed"),
        ("aws-datasite-operator", "ssm:StartSession", "allowed"),
    ]:
        assert case in listed, case
