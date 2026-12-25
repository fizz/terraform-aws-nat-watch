# The one network resource this module can create, and only where it is asked to.
# A gateway endpoint has no charge. It adds a route for the service's prefix list
# to each route table, so S3 and DynamoDB traffic stops going through the NAT.

locals {
  gateway_endpoints = merge([
    for name, endpoint in var.gateway_endpoints : {
      for service in endpoint.services : "${name}-${service}" => {
        vpc_id          = endpoint.vpc_id
        route_table_ids = endpoint.route_table_ids
        service         = service
      }
    }
  ]...)
}

resource "aws_vpc_endpoint" "gateway" {
  for_each = local.gateway_endpoints

  vpc_id            = each.value.vpc_id
  service_name      = "com.amazonaws.${local.region}.${each.value.service}"
  vpc_endpoint_type = "Gateway"
  route_table_ids   = each.value.route_table_ids
  tags              = merge(local.tags, { Name = "${var.name}-${each.key}" })
}
