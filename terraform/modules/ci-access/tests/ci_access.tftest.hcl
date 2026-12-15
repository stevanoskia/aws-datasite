# Offline tests: the AWS provider is mocked, so nothing is created and no login is needed.
# They check what the policies say about the CI users and roles and about the boundary (the ceiling of every role
# the apply role creates). What AWS then decides is checked with the IAM policy simulator (scripts/check_guardrails.py).

mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = { account_id = "123456789012" }
  }
  mock_data "aws_region" {
    defaults = { region = "eu-north-1" }
  }
  mock_resource "aws_iam_policy" {
    defaults = { arn = "arn:aws:iam::123456789012:policy/test-boundary" }
  }
}

variables {
  name_prefix              = "test"
  state_bucket_arn         = "arn:aws:s3:::test-state"
  deploy_document_name     = "test-deploy"
  loadtest_document_name   = "test-loadtest"
  banner_document_name     = "test-banner"
  protected_role_names     = ["test-operator"]
  protected_document_names = ["SSM-SessionManagerRunShell"]
  bootstrap_state_prefix   = "00-bootstrap/"
}

run "users_can_only_assume_their_own_role" {
  assert {
    condition = (
      jsondecode(aws_iam_user_policy.plan_assume.policy).Statement[0].Resource == aws_iam_role.plan.arn
      && jsondecode(aws_iam_user_policy.apply_assume.policy).Statement[0].Resource == aws_iam_role.apply.arn
    )
    error_message = "A CI user can assume a role that is not its own."
  }

  assert {
    condition = alltrue([
      for policy in [aws_iam_user_policy.plan_assume.policy, aws_iam_user_policy.apply_assume.policy] :
      length(jsondecode(policy).Statement) == 1
      && toset(jsondecode(policy).Statement[0].Action) == toset(["sts:AssumeRole", "sts:TagSession"])
    ])
    error_message = "The CI users must have no permission except assuming their role."
  }

  assert {
    condition = (
      jsondecode(aws_iam_role.plan.assume_role_policy).Statement[0].Principal.AWS == aws_iam_user.plan.arn
      && jsondecode(aws_iam_role.apply.assume_role_policy).Statement[0].Principal.AWS == aws_iam_user.apply.arn
    )
    error_message = "A CI role trusts something other than its own user."
  }
}

run "sessions_last_one_hour_at_most" {
  assert {
    condition     = aws_iam_role.plan.max_session_duration <= 3600 && aws_iam_role.apply.max_session_duration <= 3600
    error_message = "CI sessions must not last longer than one hour."
  }
}

run "plan_role_writes_only_lock_files" {
  assert {
    condition     = endswith(aws_iam_role_policy_attachment.plan_readonly.policy_arn, ":policy/ReadOnlyAccess")
    error_message = "The plan role must only have the read-only managed policy."
  }

  assert {
    condition = (
      length(jsondecode(aws_iam_role_policy.plan_state_lock.policy).Statement) == 1
      && jsondecode(aws_iam_role_policy.plan_state_lock.policy).Statement[0].Resource == "arn:aws:s3:::test-state/*.tflock"
    )
    error_message = "The plan role may only write *.tflock files."
  }
}

run "apply_role_guardrails_are_present" {
  assert {
    condition = length(setsubtract(
      ["iam:CreateUser", "iam:CreateAccessKey", "iam:CreateLoginProfile", "iam:DeleteRolePermissionsBoundary", "ssm:StartSession", "s3:DeleteBucket",
      "sts:AssumeRole", "s3:DeleteObjectVersion", "ssm:UpdateDocument"],
      flatten([for s in jsondecode(aws_iam_role_policy.apply_guardrails.policy).Statement : s.Action if can(s.Action)])
    )) == 0
    error_message = "An explicit deny is missing from the guardrails."
  }

  assert {
    condition     = alltrue([for s in jsondecode(aws_iam_role_policy.apply_guardrails.policy).Statement : s.Effect == "Deny"])
    error_message = "The guardrail policy must contain denies only."
  }

  assert {
    condition = anytrue([
      for s in jsondecode(aws_iam_role_policy.apply_guardrails.policy).Statement :
      toset(flatten([s.Resource])) == toset([
        "arn:aws:iam::123456789012:user/test-ci-*",
        "arn:aws:iam::123456789012:role/test-ci-*",
        "arn:aws:iam::123456789012:policy/test-boundary",
        "arn:aws:iam::123456789012:role/test-operator",
      ])
    ])
    error_message = "The CI users, CI roles, the boundary and the operator role must be protected from changes by CI."
  }
}

run "new_roles_need_the_boundary" {
  assert {
    condition = alltrue([
      for s in jsondecode(aws_iam_role_policy.apply_iam_scoped.policy).Statement :
      try(s.Condition.StringEquals["iam:PermissionsBoundary"] == aws_iam_policy.boundary.arn, false)
      if length(setintersection(flatten([s.Action]), ["iam:CreateRole", "iam:PutRolePolicy", "iam:AttachRolePolicy"])) > 0
    ])
    error_message = "Roles can be created or extended without the permissions boundary."
  }

  assert {
    condition = alltrue([
      for s in jsondecode(aws_iam_policy.boundary.policy).Statement :
      contains(s.NotAction, "iam:*") if can(s.NotAction)
    ])
    error_message = "The boundary must not allow IAM changes."
  }
}

# The ways around the guardrails that were open before (found 2026-11-23, simulated 2026-12-07)
run "apply_role_cannot_get_around_its_limits" {
  assert {
    condition = anytrue([
      for s in jsondecode(aws_iam_role_policy.apply_guardrails.policy).Statement :
      s.Effect == "Deny" && contains(flatten([try(s.Action, [])]), "sts:AssumeRole") && try(s.Resource == "*", false)
    ])
    error_message = "The apply role can assume a role of its own making and leave its denies behind."
  }

  assert {
    condition = anytrue([
      for s in jsondecode(aws_iam_role_policy.apply_guardrails.policy).Statement :
      s.Effect == "Deny"
      && length(setsubtract(["s3:PutObject", "s3:DeleteObject"], flatten([try(s.Action, [])]))) == 0
      && toset(flatten([s.Resource])) == toset(["arn:aws:s3:::test-state/00-bootstrap/*"])
    ])
    error_message = "The apply role can write or delete the hand-applied stack's state."
  }

  assert {
    condition = anytrue([
      for s in jsondecode(aws_iam_role_policy.apply_guardrails.policy).Statement :
      s.Effect == "Deny" && contains(flatten([try(s.Action, [])]), "s3:DeleteObjectVersion")
      && contains(flatten([s.Resource]), "arn:aws:s3:::test-state/*")
    ])
    error_message = "The apply role can delete old state versions, the way back."
  }

  assert {
    condition = anytrue([
      for s in jsondecode(aws_iam_role_policy.apply_guardrails.policy).Statement :
      s.Effect == "Deny"
      && length(setsubtract(["ssm:UpdateDocument", "ssm:DeleteDocument"], flatten([try(s.Action, [])]))) == 0
      && toset(flatten([s.Resource])) == toset(["arn:aws:ssm:eu-north-1:123456789012:document/SSM-SessionManagerRunShell"])
    ])
    error_message = "The apply role can change the session settings document."
  }
}

run "the_boundary_closes_the_same_ways" {
  assert {
    condition = !contains(flatten([
      for s in jsondecode(aws_iam_policy.boundary.policy).Statement : flatten([try(s.Action, [])]) if s.Effect == "Allow"
    ]), "iam:PassRole")
    error_message = "Roles under the boundary may pass roles to services."
  }

  assert {
    condition = length(setsubtract(["ssm:StartSession", "ssm:ResumeSession", "sts:AssumeRole"], flatten([
      for s in jsondecode(aws_iam_policy.boundary.policy).Statement :
      flatten([try(s.Action, [])]) if s.Effect == "Deny" && try(s.Resource == "*", false)
    ]))) == 0
    error_message = "Roles under the boundary can open sessions or assume roles."
  }

  assert {
    condition = anytrue([
      for s in jsondecode(aws_iam_policy.boundary.policy).Statement :
      s.Effect == "Deny" && contains(flatten([try(s.Action, [])]), "s3:*")
      && toset(flatten([s.Resource])) == toset(["arn:aws:s3:::test-state", "arn:aws:s3:::test-state/*"])
    ])
    error_message = "Roles under the boundary can reach the state bucket."
  }

  assert {
    condition = anytrue([
      for s in jsondecode(aws_iam_policy.boundary.policy).Statement :
      s.Effect == "Deny"
      && length(setsubtract(["ssm:UpdateDocument", "ssm:DeleteDocument"], flatten([try(s.Action, [])]))) == 0
      && toset(flatten([s.Resource])) == toset(["arn:aws:ssm:eu-north-1:123456789012:document/SSM-SessionManagerRunShell"])
    ])
    error_message = "Roles under the boundary can change the session settings document."
  }
}
