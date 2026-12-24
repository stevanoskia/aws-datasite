# 10-network: the project's network and the private access path. Applied by the CI pipeline.
#
#   module.network   VPC, 3 subnet tiers × 2 AZs, route tables, S3 endpoint, flow logs
#   module.nat       NAT instance in a public subnet
#   aws_route        app tier → internet via the NAT instance (connects the two modules)
#   module.nat_schedule  NAT on weekdays 07:00-19:00 only
#   test instance    temporary, for the isolation proofs (test-instance.tf)

# The boundary is created by 00-bootstrap; every role this stack creates must carry it
data "aws_iam_policy" "boundary" {
  name = "${var.project}-boundary"
}

module "network" {
  source = "../../modules/network"

  name_prefix = var.project
  vpc_cidr    = var.vpc_cidr
}

module "nat" {
  source = "../../modules/nat-instance"

  name_prefix              = var.project
  vpc_id                   = module.network.vpc_id
  subnet_id                = module.network.public_subnet_ids[var.instance_az_index]
  client_cidrs             = module.network.app_subnet_cidrs
  metrics_namespace        = "aws-datasite/servers" # shown by Grafana's dashboard "Servers" (40-observability)
  permissions_boundary_arn = data.aws_iam_policy.boundary.arn
}

# The only way out of the app tier. The db tier gets no such route: it can't reach the internet at all.
resource "aws_route" "app_to_nat" {
  route_table_id         = module.network.app_route_table_id
  destination_cidr_block = "0.0.0.0/0"
  network_interface_id   = module.nat.network_interface_id
}

# The operator role moved to 00-bootstrap (applied by hand), so the CI pipeline no longer manages it.
# Terraform only forgets it here; "destroy = false" keeps the role itself untouched in AWS.
removed {
  from = module.operator

  lifecycle {
    destroy = false
  }
}

module "nat_schedule" {
  source = "../../modules/scheduler"

  name_prefix              = var.project
  name                     = "nat"
  instance_ids             = [module.nat.instance_id]
  permissions_boundary_arn = data.aws_iam_policy.boundary.arn
}
