# This fixture has no provider, backend, resource or data source.
terraform {
  required_version = ">= 1.5"
}

variable "cluster" {
  type = object({
    name     = string
    region   = string
    revision = string
    ready    = bool
    zoa      = string
  })
}

output "annotations" {
  value = {
    cluster_name = var.cluster.name
    aws_region   = var.cluster.region
    git_revision = var.cluster.revision
  }

  precondition {
    condition     = var.cluster.ready
    error_message = "Simulated prerequisite failure for ${var.cluster.name}."
  }
}


output "infrastructure" {
  value = { revision = 1, zoa = var.cluster.zoa }
}
